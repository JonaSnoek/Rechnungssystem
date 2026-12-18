"""Manuelle Zahlungserinnerungen.

Die Erinnerung ist bewusst *nur manuell*: es gibt keinen Scheduler-Hook und
keinen automatischen Versand. Der Betrag kommt aus dem Kontostand
(``Account.balance_cents``, negativ = Schuld), nicht aus einer alten Rechnung –
dadurch sind Einzahlungen und Gutscheine sofort berücksichtigt.

Die Dringlichkeit wird aus dem ältesten noch ungedeckten Kontoeintrag
abgeleitet. Jede Stufe hat einen eigenen Text und ein eigenes Design; die Mail
enthält ausschließlich den offenen Betrag und den Kontostand, bewusst **keinen**
Zahlungslink.

Der Versand ändert keinen Kontostand und keinen Rechnungsstatus. Fehlgeschlagene
Mails werden über das Audit-Log sichtbar, nicht über neue Datenbankfelder.
"""

from __future__ import annotations

import enum
import logging
import re
from dataclasses import dataclass
from datetime import datetime

from markupsafe import escape
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..email_templates import wrap_html_document
from ..mailer import Mailer, SendResult
from ..models import Account, AuditLog, LedgerEntry, Person, utcnow
from ..money import format_cents
from ..secrets_store import get_store
from ..settings_service import Settings
from .mail_factory import build_mailer

log = logging.getLogger(__name__)

AUDIT_SENT = "reminder.sent"
AUDIT_FAILED = "reminder.failed"


class ReminderLevel(int, enum.Enum):
    """Vier eskalierende Dringlichkeitsstufen."""

    FREUNDLICH = 1
    ERINNERUNG = 2
    DRINGEND = 3
    MAHNUNG = 4


@dataclass(frozen=True)
class LevelInfo:
    level: ReminderLevel
    label: str
    name: str
    days_from: int
    days_to: int | None
    subject: str
    banner: str
    intro: str
    closing: str
    accent: str
    soft: str


LEVELS: dict[ReminderLevel, LevelInfo] = {
    ReminderLevel.FREUNDLICH: LevelInfo(
        level=ReminderLevel.FREUNDLICH,
        label="1 · Freundlich",
        name="Freundliche Erinnerung",
        days_from=0,
        days_to=7,
        subject="Kleine Erinnerung an deinen offenen Betrag",
        banner="Nur eine kurze Erinnerung",
        intro=(
            "auf deinem Konto ist noch ein offener Betrag. Vielleicht ist das "
            "einfach untergegangen – dann schau bitte einmal drauf."
        ),
        closing="Danke, dass du den Betrag bald begleichst.",
        accent="#2f8f67",
        soft="#e8f6ef",
    ),
    ReminderLevel.ERINNERUNG: LevelInfo(
        level=ReminderLevel.ERINNERUNG,
        label="2 · Erinnerung",
        name="Erinnerung",
        days_from=8,
        days_to=14,
        subject="Zahlungserinnerung – offener Betrag",
        banner="Zahlungserinnerung",
        intro=(
            "der Betrag auf deinem Konto ist seit einiger Zeit offen. Bitte "
            "begleiche ihn in den nächsten Tagen."
        ),
        closing="Bitte melde dich, falls etwas nicht stimmt.",
        accent="#a86b12",
        soft="#fff5df",
    ),
    ReminderLevel.DRINGEND: LevelInfo(
        level=ReminderLevel.DRINGEND,
        label="3 · Dringend",
        name="Dringende Erinnerung",
        days_from=15,
        days_to=30,
        subject="Dringende Zahlungserinnerung",
        banner="Dringend",
        intro=(
            "der offene Betrag auf deinem Konto ist jetzt länger als zwei Wochen "
            "fällig. Bitte überweise ihn zeitnah."
        ),
        closing="Bitte melde dich bei Rückfragen.",
        accent="#bf5320",
        soft="#fff0e6",
    ),
    ReminderLevel.MAHNUNG: LevelInfo(
        level=ReminderLevel.MAHNUNG,
        label="4 · Mahnung",
        name="Letzte Mahnung",
        days_from=31,
        days_to=None,
        subject="Letzte Mahnung – offener Betrag",
        banner="Letzte Mahnung",
        intro=(
            "der Betrag ist seit über 30 Tagen offen. Hiermit mahne ich ihn "
            "letztmalig an; bitte begleiche ihn umgehend."
        ),
        closing="Bitte melde dich umgehend, falls der Betrag bereits gezahlt wurde.",
        accent="#a02020",
        soft="#fdeaea",
    ),
}

LEVEL_LIST = [LEVELS[level] for level in ReminderLevel]


@dataclass(frozen=True)
class ReminderCandidate:
    """Eine Person mit offenem Betrag und der vorgeschlagenen Stufe."""

    person_id: int
    first_name: str
    name: str
    email: str
    balance_cents: int
    due_cents: int
    currency: str
    since: datetime | None
    days_overdue: int | None
    level: ReminderLevel
    last_reminder_at: datetime | None = None
    last_reminder_level: ReminderLevel | None = None


def suggest_level(days_overdue: int | None) -> ReminderLevel:
    """Stufe aus der Dauer des offenen Betrags ableiten (Vorschlag, kein Zwang)."""
    if days_overdue is None or days_overdue <= 7:
        return ReminderLevel.FREUNDLICH
    if days_overdue <= 14:
        return ReminderLevel.ERINNERUNG
    if days_overdue <= 30:
        return ReminderLevel.DRINGEND
    return ReminderLevel.MAHNUNG


def level_for_days(days_overdue: int | None) -> LevelInfo:
    return LEVELS[suggest_level(days_overdue)]


def coerce_level(value, default: ReminderLevel | None = None) -> ReminderLevel:
    """Formularwert zu einer Stufe machen; ungültige Werte fallen zurück."""
    fallback = default or ReminderLevel.FREUNDLICH
    try:
        return ReminderLevel(int(value))
    except (TypeError, ValueError):
        return fallback


def _days_since(since: datetime | None, now: datetime) -> int | None:
    if since is None:
        return None
    return max(0, (now - since).days)


def _unpaid_since_map(entries) -> dict[int, datetime]:
    """Startdatum des aktuell ungedeckten Zeitraums je Person.

    Der Kontostand ist die laufende Summe aller Buchungen. Ein Vorzeichenwechsel
    von >= 0 auf < 0 markiert den Beginn der aktuellen Schuld; geht der Saldo
    wieder mindestens auf 0 zurück, beginnt die Zählung neu.
    """
    result: dict[int, datetime] = {}
    running: dict[int, int] = {}
    for entry in entries:
        person_id = int(entry.person_id)
        running[person_id] = running.get(person_id, 0) + int(entry.amount_cents)
        if running[person_id] < 0:
            result.setdefault(person_id, entry.created_at)
        else:
            result.pop(person_id, None)
    return result


def _last_reminder_map(session: Session, person_ids: list[int]) -> dict[int, tuple]:
    """Letzten manuellen Versand je Person aus dem Audit-Log lesen."""
    if not person_ids:
        return {}
    targets = {str(pid): pid for pid in person_ids}
    rows = (
        session.execute(
            select(AuditLog)
            .where(
                AuditLog.action.in_([AUDIT_SENT, AUDIT_FAILED]),
                AuditLog.target.in_(list(targets)),
            )
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        )
        .scalars()
        .all()
    )
    result: dict[int, tuple] = {}
    for row in rows:
        person_id = targets.get(row.target or "")
        if not person_id or person_id in result:
            continue
        match = re.search(r"stufe=(\d+)", row.detail or "")
        level = coerce_level(match.group(1)) if match else None
        result[person_id] = (row.created_at, level, row.action == AUDIT_SENT)
    return result


def _candidate(
    account: Account,
    person: Person,
    since: datetime | None,
    now: datetime,
    last: tuple | None,
) -> ReminderCandidate:
    balance = int(account.balance_cents)
    days = _days_since(since, now)
    return ReminderCandidate(
        person_id=int(person.id),
        first_name=person.first_name,
        name=person.full_name,
        email=person.email,
        balance_cents=balance,
        due_cents=max(0, -balance),
        currency=account.currency or "EUR",
        since=since,
        days_overdue=days,
        level=suggest_level(days),
        last_reminder_at=last[0] if last else None,
        last_reminder_level=last[1] if last else None,
    )


def collect_reminders(
    session: Session, *, now: datetime | None = None
) -> list[ReminderCandidate]:
    """Alle Personen mit negativem Kontostand, dringendste zuerst."""
    now = now or utcnow()
    rows = (
        session.execute(
            select(Account, Person)
            .join(Person, Account.person_id == Person.id)
            .where(Account.balance_cents < 0)
        )
        .all()
    )
    if not rows:
        return []
    person_ids = [int(account.person_id) for account, _ in rows]
    entries = (
        session.execute(
            select(LedgerEntry)
            .where(LedgerEntry.person_id.in_(person_ids))
            .order_by(LedgerEntry.person_id, LedgerEntry.created_at, LedgerEntry.id)
        )
        .scalars()
        .all()
    )
    since_map = _unpaid_since_map(entries)
    last_map = _last_reminder_map(session, person_ids)
    candidates = [
        _candidate(
            account,
            person,
            since_map.get(int(person.id)),
            now,
            last_map.get(int(person.id)),
        )
        for account, person in rows
    ]
    candidates.sort(
        key=lambda candidate: (candidate.days_overdue or 0, candidate.due_cents),
        reverse=True,
    )
    return candidates


def candidate_for(
    session: Session, person_id: int, *, now: datetime | None = None
) -> ReminderCandidate | None:
    """Eine einzelne Person – auch mit ausgeglichenem Konto (für die Vorschau)."""
    now = now or utcnow()
    row = (
        session.execute(
            select(Account, Person)
            .join(Person, Account.person_id == Person.id)
            .where(Account.person_id == person_id)
        )
        .first()
    )
    if row is None:
        return None
    account, person = row
    entries = (
        session.execute(
            select(LedgerEntry)
            .where(LedgerEntry.person_id == person_id)
            .order_by(LedgerEntry.created_at, LedgerEntry.id)
        )
        .scalars()
        .all()
    )
    since = _unpaid_since_map(entries).get(int(person_id))
    last_map = _last_reminder_map(session, [int(person_id)])
    return _candidate(account, person, since, now, last_map.get(int(person_id)))


def _escape(value) -> str:
    return str(escape(str(value)))


def build_reminder_message(
    candidate: ReminderCandidate,
    level: ReminderLevel,
    *,
    app_name: str,
    date_format: str = "%d.%m.%Y",
) -> tuple[str, str, str]:
    """Subject, Klartext und HTML einer Zahlungserinnerung.

    Absichtlich ohne PayPal-Link und ohne Rechnungs-Historie: die Mail nennt
    nur den noch zu bezahlenden Betrag und den Kontostand.
    """
    info = LEVELS[coerce_level(level, candidate.level)]
    amount = format_cents(candidate.due_cents, candidate.currency)
    balance = format_cents(candidate.balance_cents, candidate.currency)
    since = (
        candidate.since.strftime(date_format) if candidate.since is not None else "—"
    )
    subject = f"{info.subject} - {app_name}"

    text_lines = [
        f"Hallo {candidate.first_name},",
        "",
        info.intro,
        "",
        f"Noch zu bezahlen: {amount}",
        f"Kontostand:      {balance}",
        f"Offen seit:      {since}",
        "",
        info.closing,
        "",
        f"Viele Grüße, {app_name}",
    ]
    text = "\n".join(text_lines)

    rows_html = "".join(
        "<tr>"
        f'<td style="padding:6px 12px 6px 0;color:#555">{_escape(label)}</td>'
        f'<td style="padding:6px 0;font-weight:600">{_escape(value)}</td>'
        "</tr>"
        for label, value in (
            ("Noch zu bezahlen", amount),
            ("Kontostand", balance),
            ("Offen seit", since),
        )
    )
    body = (
        f'<div style="background:{info.soft};border-left:5px solid {info.accent};'
        'padding:14px 16px;border-radius:6px;margin:0 0 18px">'
        f'<div style="color:{info.accent};font-size:13px;font-weight:700;'
        'letter-spacing:.04em;text-transform:uppercase">'
        f"{_escape(info.banner)}</div>"
        f'<p style="margin:6px 0 0">{_escape(info.intro)}</p>'
        "</div>"
        f'<div style="background:{info.accent};color:#fff;padding:18px;'
        'border-radius:8px;text-align:center;margin-bottom:18px">'
        '<div style="font-size:13px;opacity:.85">Noch zu bezahlen</div>'
        f'<div style="font-size:30px;font-weight:700;margin-top:4px">{_escape(amount)}</div>'
        "</div>"
        f"<table>{rows_html}</table>"
        f"<p>{_escape(info.closing)}</p>"
    )
    footer = f"{_escape(info.label)} · Stufe {info.level.value} von 4"
    html_body = wrap_html_document(
        body=body,
        subject=subject,
        app_name=app_name,
        invoice_number="",
        period="Zahlungserinnerung",
        footer=footer,
    )
    return subject, text, html_body


def send_reminder(
    session: Session,
    settings: Settings,
    candidate: ReminderCandidate | None,
    *,
    level: ReminderLevel,
    mailer: Mailer | None = None,
) -> SendResult:
    """Einen Versand durchführen – ohne jede Buchung oder Statusänderung."""
    if candidate is None or candidate.due_cents <= 0:
        return SendResult(ok=False, error="Für diese Person ist kein Betrag offen")

    subject, text, html = build_reminder_message(
        candidate, level, app_name=settings.app_name
    )
    active = mailer or build_mailer(settings, get_store())
    try:
        result = active.send(
            to=candidate.email, subject=subject, text_body=text, html_body=html
        )
    except Exception as exc:  # noqa: BLE001 - SMTP must never break the request
        log.warning("Zahlungserinnerung fehlgeschlagen fuer %s: %s", candidate.email, exc)
        return SendResult(ok=False, error=str(exc)[:500])

    if result.ok:
        log.info("Zahlungserinnerung (Stufe %s) an %s versendet", level.value, candidate.email)
    else:
        log.warning(
            "Zahlungserinnerung (Stufe %s) an %s fehlgeschlagen: %s",
            level.value,
            candidate.email,
            result.error,
        )
    # Der Session wird absichtlich nichts hinzugefügt: die Erinnerung ist nur
    # eine Mail und verändert weder Konto noch Rechnung.
    _ = session
    return result


__all__ = [
    "AUDIT_FAILED",
    "AUDIT_SENT",
    "LEVELS",
    "LEVEL_LIST",
    "ReminderCandidate",
    "ReminderLevel",
    "build_reminder_message",
    "candidate_for",
    "coerce_level",
    "collect_reminders",
    "level_for_days",
    "send_reminder",
    "suggest_level",
]
