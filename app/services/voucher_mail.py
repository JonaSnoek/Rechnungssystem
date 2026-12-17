"""Bestätigungs-Mail nach dem Einlösen eines Gutscheins.

Der Geld-Teil liegt in :mod:`app.services.vouchers`; dieses Modul ist nur fuer
die Benachrichtigung zustaendig. Wie bei den Einzahlungen gilt:

* erst die Gutschrift committen, dann mailen – ein kaputter SMTP-Server darf
  niemals eine bereits gebuchte Gutschrift verwerfen;
* der Mailstatus liegt in eigenen Spalten und aendert weder Kontostand noch
  Gutscheinstatus;
* ein erneuter Versand bucht nichts ein zweites Mal.
"""

from __future__ import annotations

import logging
import time

from markupsafe import escape
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..email_templates import wrap_html_document
from ..mailer import Mailer, SendResult
from ..models import (
    LedgerEntry,
    Person,
    Voucher,
    VoucherEmailStatus,
    VoucherStatus,
    utcnow,
)
from ..money import format_cents
from ..settings_service import Settings

log = logging.getLogger(__name__)

PENDING_STATUSES = (VoucherEmailStatus.OFFEN, VoucherEmailStatus.FEHLGESCHLAGEN)

VOUCHER_EMAIL_LABELS = {
    VoucherEmailStatus.OFFEN: "versenden noch ausstehend",
    VoucherEmailStatus.GESENDET: "Bestaetigung versendet",
    VoucherEmailStatus.FEHLGESCHLAGEN: "Versand fehlgeschlagen",
    VoucherEmailStatus.NICHT_GESENDET: "ohne E-Mail erfasst",
}


def _escape(value) -> str:
    """HTML-escapen und als ``str`` zurueckgeben (kein ``Markup``)."""
    return str(escape(str(value)))


def build_voucher_message(
    voucher: Voucher,
    person: Person,
    entry: LedgerEntry,
    *,
    app_name: str,
    date_format: str = "%d.%m.%Y",
) -> tuple[str, str, str]:
    """Subject, Text und HTML für eine Gutschein-Bestaetigung."""
    currency = voucher.currency or "EUR"
    amount = format_cents(int(voucher.amount_cents), currency)
    occasion = (voucher.occasion or "").strip() or "Gutschein"
    created_on = (voucher.created_at or utcnow()).strftime(date_format)
    redeemed_on = (voucher.redeemed_at or utcnow()).strftime(date_format)
    booked_on = (entry.created_at or utcnow()).strftime(date_format)
    before = format_cents(int(entry.balance_before_cents), currency)
    after = format_cents(int(entry.balance_after_cents), currency)

    subject = f"Gutschein {voucher.code} eingelöst - {app_name}"

    text_lines = [
        f"Hallo {person.first_name},",
        "",
        f"dein Gutschein {voucher.code} über {amount} wurde am {redeemed_on} "
        "eingelöst und auf dein Konto gutgeschrieben.",
        "",
        f"Gutscheincode:  {voucher.code}",
        f"Betrag:         {amount}",
        f"Anlass:         {occasion}",
        f"Erstellt am:    {created_on}",
        f"Eingelöst am:   {redeemed_on}",
        f"Buchung:        {entry.entry_type.value} #{entry.id} vom {booked_on}",
    ]
    if voucher.created_by:
        text_lines.append(f"Erstellt von:   {voucher.created_by}")
    if voucher.note:
        text_lines.append(f"Notiz:          {voucher.note}")
    text_lines += [
        "",
        f"Kontostand vorher:  {before}",
        f"Gutschrift:         {amount}",
        f"Kontostand jetzt:   {after}",
        "",
        "Die Gutschrift steht als eigene Kontobewegung (GUTSCHEIN) fest und wird "
        "bei der nächsten Abrechnung automatisch berücksichtigt.",
        "",
        f"Viele Grüße, {app_name}",
    ]
    text = "\n".join(text_lines)

    rows = [
        ("Gutscheincode", voucher.code),
        ("Betrag", amount),
        ("Anlass", occasion),
        ("Erstellt am", created_on),
        ("Eingelöst am", redeemed_on),
    ]
    if voucher.created_by:
        rows.append(("Erstellt von", voucher.created_by))
    if voucher.note:
        rows.append(("Notiz", voucher.note))
    rows += [
        ("Buchung", f"{entry.entry_type.value} #{entry.id} vom {booked_on}"),
        ("Kontostand vorher", before),
        ("Gutschrift", amount),
        ("Kontostand jetzt", after),
    ]
    rows_html = "".join(
        "<tr>"
        f"<td>{_escape(label)}</td>"
        f"<td>{_escape(value)}</td>"
        "</tr>"
        for label, value in rows
    )

    html_body = wrap_html_document(
        body=(
            "<p>Hallo "
            + _escape(person.first_name)
            + ",</p><p>dein Gutschein <strong>"
            + _escape(voucher.code)
            + "</strong> über <strong>"
            + _escape(amount)
            + "</strong> wurde am "
            + _escape(redeemed_on)
            + " eingelöst und auf dein Konto gutgeschrieben.</p><table>"
            + rows_html
            + "</table><p>Die Gutschrift steht als eigene Kontobewegung "
            + "(GUTSCHEIN) fest und wird bei der nächsten Abrechnung "
            + "automatisch berücksichtigt.</p><p>Viele Grüße, "
            + _escape(app_name)
            + "</p>"
        ),
        subject=subject,
        app_name=app_name,
        invoice_number="",
        period=redeemed_on,
        footer=f"Gutschein {_escape(voucher.code)} &middot; eingelöst am {_escape(redeemed_on)}",
    )
    return subject, text, html_body


def send_voucher_confirmation(
    session: Session,
    settings: Settings,
    voucher: Voucher,
    *,
    mailer: Mailer | None = None,
    retry_attempts: int = 2,
    retry_delay: float = 1.0,
    commit: bool = True,
) -> SendResult:
    """Eine Bestätigung senden – ohne Gutschrift oder Status zu aendern."""
    if voucher.status != VoucherStatus.EINGELOEST:
        return SendResult(ok=False, error="Gutschein ist noch nicht eingelöst")

    person = voucher.redeemed_by_person
    if person is None and voucher.redeemed_by_person_id:
        person = session.get(Person, voucher.redeemed_by_person_id)
    entry = session.execute(
        select(LedgerEntry).where(LedgerEntry.voucher_id == voucher.id)
    ).scalar_one_or_none()

    if person is None or entry is None:
        result = SendResult(ok=False, error="Person oder Buchung nicht gefunden")
        _mark_failed(voucher, result.error)
        if commit:
            session.commit()
        return result
    if not (person.email or "").strip():
        result = SendResult(ok=False, error="Keine E-Mail-Adresse hinterlegt")
        _mark_failed(voucher, result.error)
        if commit:
            session.commit()
        return result

    voucher.email_attempts = int(voucher.email_attempts or 0) + 1
    subject, text, html = build_voucher_message(
        voucher, person, entry, app_name=settings.app_name
    )

    result = SendResult(ok=False, error="nicht versendet")
    for attempt in range(1, max(1, retry_attempts) + 1):
        active = mailer or _default_mailer(settings)
        result = active.send(to=person.email, subject=subject, text_body=text, html_body=html)
        if result.ok:
            break
        log.warning(
            "Gutscheinbestaetigung fehlgeschlagen (Versuch %s/%s) fuer %s: %s",
            attempt,
            retry_attempts,
            person.email,
            result.error,
        )
        if attempt < retry_attempts and retry_delay > 0:
            time.sleep(retry_delay * attempt)

    if result.ok:
        voucher.email_status = VoucherEmailStatus.GESENDET
        voucher.email_sent_at = utcnow()
        voucher.email_error = None
        log.info("Gutscheinbestaetigung fuer %s an %s versendet", voucher.code, person.email)
    else:
        _mark_failed(voucher, result.error or "unbekannt")

    if commit:
        session.commit()
    return result


def _mark_failed(voucher: Voucher, error: str) -> None:
    voucher.email_status = VoucherEmailStatus.FEHLGESCHLAGEN
    voucher.email_error = str(error)[:1000]


def _default_mailer(settings: Settings) -> Mailer:
    from .billing import build_mailer, get_store

    return build_mailer(settings, get_store())


def pending_vouchers(session: Session, *, limit: int = 100) -> list[Voucher]:
    """Eingelöste Gutscheine, deren Bestätigung noch aussteht."""
    return list(
        session.execute(
            select(Voucher)
            .where(
                Voucher.status == VoucherStatus.EINGELOEST,
                Voucher.email_status.in_(PENDING_STATUSES),
            )
            .order_by(Voucher.redeemed_at, Voucher.id)
            .limit(limit)
        ).scalars()
    )


def retry_pending_voucher_emails(
    session: Session,
    settings: Settings,
    *,
    mailer: Mailer | None = None,
    limit: int = 100,
    retry_attempts: int = 1,
    retry_delay: float = 0.0,
    commit: bool = True,
) -> dict:
    """Offene Bestätigungen nachsenden, ohne irgendetwas zu buchen."""
    stats = {"considered": 0, "sent": 0, "failed": 0}
    for voucher in pending_vouchers(session, limit=limit):
        stats["considered"] += 1
        result = send_voucher_confirmation(
            session,
            settings,
            voucher,
            mailer=mailer,
            retry_attempts=retry_attempts,
            retry_delay=retry_delay,
            commit=False,
        )
        if result.ok:
            stats["sent"] += 1
        else:
            stats["failed"] += 1
    if commit:
        session.commit()
    return stats


__all__ = [
    "PENDING_STATUSES",
    "VOUCHER_EMAIL_LABELS",
    "build_voucher_message",
    "pending_vouchers",
    "retry_pending_voucher_emails",
    "send_voucher_confirmation",
]
