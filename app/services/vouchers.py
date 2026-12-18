"""Gutscheine: erstellen, drucken (QR) und genau einmal einlösen.

Design-Entscheidungen (bewusst einfach und sicher):
- Ein Gutschein ist generisch (kein Name auf dem Gutschein), traegt einen
  eindeutigen Code, Betrag und Anlass. Er wird erst bei der Einlösung einer Person
  zugeordnet.
- Einmaligkeit wird auf DB-Ebene erzwungen: atomarer Statuswechsel OFFEN->EINGELOEST
  *und* UNIQUE(ledger_entries.voucher_id). Ein doppeltes Einlösen (auch parallel /
  doppelter Submit) kann daher nie zweimal gutschreiben.
- Die Gutschrift ist eine eigene, nachvollziehbare Kontobewegung (GUTSCHEIN) über
  den bestehenden Ledger-Mechanismus (append-only, Integer-Cents, kein Double-Booking).
- Kein neues Python-Paket: QR-Codes werden als SVG mit dem bereits installierten
  ``qrcode`` erzeugt; das Drucken läuft über eine schön gestaltete Druckansicht
  (Browser "Als PDF speichern" / Drucken, A4).
"""

from __future__ import annotations

import io
import logging
import re
import secrets
from dataclasses import dataclass
from urllib.parse import quote

import qrcode
import qrcode.image.svg
from markupsafe import escape
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from ..models import (
    LedgerEntry,
    LedgerEntryType,
    Person,
    Voucher,
    VoucherEmailStatus,
    VoucherStatus,
    utcnow,
)
from ..money import MoneyError, format_cents, parse_to_cents
from .accounts import get_or_create_account

log = logging.getLogger(__name__)

# Zeichensatz ohne leicht verwechselbare Zeichen (0/O, 1/I/L).
_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_PREFIX = "GS-"
CODE_GROUP = 4
CODE_GROUPS = 3  # GS-XXXX-XXXX-XXXX
CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9-]{4,38}[A-Z0-9]$")


class VoucherError(ValueError):
    """Benutzerfehler rund um Gutscheine (kein 500)."""


@dataclass
class RedeemResult:
    voucher: Voucher
    entry: LedgerEntry
    already_redeemed: bool = False


@dataclass(frozen=True)
class DeletedVoucher:
    """Daten des gelöschten Gutscheins für Flash und Audit-Log."""

    code: str
    amount_cents: int
    currency: str
    status: VoucherStatus
    person_name: str | None = None
    entry_id: int | None = None

    @property
    def was_redeemed(self) -> bool:
        return self.status == VoucherStatus.EINGELOEST


def normalize_code(raw: str) -> str:
    """Normalisiere eine Eingabe (Scan/Tippen) zu einem kanonischen Code."""
    code = (raw or "").strip().upper()
    # erlaubte Trennzeichen vereinheitlichen
    code = re.sub(r"[\s_]+", "-", code)
    code = re.sub(r"[^A-Z0-9-]", "", code)
    code = re.sub(r"-+", "-", code).strip("-")
    if not code:
        return ""
    # Fehlende Trennzeichen tolerieren: GSXXXXXXXXXXXX und XXXXXXXXXXXX
    # werden beide zum kanonischen GS-XXXX-XXXX-XXXX.
    if "-" not in code and re.fullmatch(r"[A-Z0-9]{8,24}", code):
        body = code[2:] if code.startswith("GS") else code
        if len(body) >= 8:
            code = CODE_PREFIX + "-".join(
                body[i : i + CODE_GROUP] for i in range(0, len(body), CODE_GROUP)
            )
    return code


def generate_code(length_groups: int = CODE_GROUPS, group: int = CODE_GROUP) -> str:
    body = "".join(secrets.choice(_ALPHABET) for _ in range(length_groups * group))
    return CODE_PREFIX + "-".join(body[i : i + group] for i in range(0, len(body), group))


def _unique_code(session: Session) -> str:
    for _ in range(20):
        code = generate_code()
        exists = session.execute(select(Voucher.id).where(Voucher.code == code)).scalar_one_or_none()
        if exists is None:
            return code
    raise VoucherError("Konnte keinen eindeutigen Gutscheincode erzeugen. Bitte erneut versuchen.")


def create_vouchers(
    session: Session,
    *,
    amount_cents: int,
    currency: str = "EUR",
    occasion: str = "",
    note: str | None = None,
    count: int = 1,
    created_by: str | None = None,
) -> list[Voucher]:
    """Erzeuge *count* offene Gutscheine (noch nicht committed)."""
    amount = int(amount_cents)
    if amount <= 0:
        raise MoneyError("Der Gutscheinbetrag muss größer als 0 sein.")
    if count < 1 or count > 40:
        raise VoucherError("Bitte zwischen 1 und 40 Gutscheine auf einmal erstellen.")

    created: list[Voucher] = []
    seen: set[str] = set()
    for _ in range(count):
        # Code auch innerhalb der laufenden, noch nicht geflushten Session eindeutig halten.
        for _try in range(20):
            code = _unique_code(session)
            if code not in seen:
                break
        else:
            raise VoucherError("Konnte keinen eindeutigen Gutscheincode erzeugen.")
        seen.add(code)
        voucher = Voucher(
            code=code,
            amount_cents=amount,
            currency=(currency or "EUR").upper(),
            occasion=(occasion or "").strip()[:160],
            note=(note or "").strip() or None,
            status=VoucherStatus.OFFEN,
            created_at=utcnow(),
            created_by=created_by,
        )
        session.add(voucher)
        created.append(voucher)
    session.flush()
    return created


def get_voucher_by_code(session: Session, code: str) -> Voucher | None:
    norm = normalize_code(code)
    if not norm:
        return None
    return session.execute(select(Voucher).where(Voucher.code == norm)).scalar_one_or_none()


def qr_svg_data_uri(text: str) -> str:
    """QR-Code als data:-URI (SVG), ohne externe Abhängigkeit/Datei."""
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=2,
    )
    qr.add_data(text)
    qr.make(fit=True)
    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    svg = buf.getvalue().decode("utf-8")
    # als data URI einbetten (für die Druckansicht)
    return "data:image/svg+xml;charset=utf-8," + quote(svg, safe="")


def voucher_payload(voucher: Voucher) -> str:
    """Der Inhalt, der im QR/Barcode steckt (der Code selbst)."""
    return voucher.code


def render_voucher_sheet(vouchers: list[Voucher], *, app_name: str, base_url: str = "") -> str:
    """Erzeuge eine eigenständige, druckschöne HTML-Seite (A4) für Gutscheine.

    Rückgabe ist ein kompletter HTML-String. Der Aufrufer liefert ihn als Response
    mit print-CSS; der Browser kann daraus direkt "Als PDF speichern".
    """
    items = []
    for v in vouchers:
        code = v.code
        amount = format_cents(int(v.amount_cents), v.currency or "EUR")
        occasion = escape(v.occasion or "Gutschein")
        note_html = f'<div class="voucher-note">{escape(v.note)}</div>' if v.note else ""
        qr = qr_svg_data_uri(voucher_payload(v))
        # dezenter "Barcode" als Code-128-ähnliche Optik ist ohne Lib aufwändig;
        # wir liefern den Code maschinenlesbar als QR + gut lesbar als Text/Codezeile.
        items.append(
            f"""
            <article class="voucher">
              <div class="voucher-left">
                <div class="brand">{escape(app_name)}</div>
                <div class="ribbon">Wertgutschein</div>
                <div class="occasion">{occasion}</div>
                <div class="amount">{escape(amount)}</div>
                <div class="meta">Gutschein-Code</div>
                <div class="code">{escape(code)}</div>
                {note_html}
                <div class="foot">
                  <span>Einlösbar im {escape(app_name)}</span>
                  <span class="once">nur einmal gültig</span>
                </div>
              </div>
              <div class="voucher-right">
                <div class="qr-wrap"><img class="qr" src="{qr}" alt="QR {escape(code)}"></div>
                <div class="qr-caption">zum Einlösen scannen</div>
                <div class="code small">{escape(code)}</div>
              </div>
              <div class="cut" aria-hidden="true"></div>
            </article>"""
        )

    cards = "\n".join(items) or '<p class="empty">Keine Gutscheine ausgewählt.</p>'
    title = f"Gutscheine - {app_name}"
    # Klarer Weg zurück zur Verwaltung, damit nach dem Erstellen sofort wieder
    # neue Gutscheine angelegt werden können.
    back_url = f"{base_url.rstrip('/')}/gutscheine/" if base_url else "./"
    return f"""<!doctype html>
<html lang="de">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{escape(title)}</title>
  <style>
    :root {{
      --ink: #1a1a1a;
      --muted: #5a5a5a;
      --brand: #1f6a4a;
      --brand2: #2f8f67;
      --paper: #fffdf8;
      --gold: #caa24a;
      --line: #e6dfcf;
    }}
    * {{ box-sizing: border-box; }}
    body {{ margin: 0; background: #f2efe8; color: var(--ink); font-family: "Georgia", "Times New Roman", serif; }}
    .toolbar {{ position: sticky; top: 0; z-index: 5; display: flex; gap: 12px; align-items: center;
               padding: 12px 20px; background: #fff; border-bottom: 1px solid #ddd; font-family: system-ui, -apple-system, Segoe UI, sans-serif; }}
    .toolbar .hint {{ color: #444; font-size: 14px; }}
    .toolbar button {{ background: var(--brand); color: #fff; border: 0; padding: 10px 16px; border-radius: 8px;
                       font-size: 14px; font-weight: 600; cursor: pointer; }}
    .toolbar a {{ color: var(--brand); font-size: 14px; text-decoration: none; }}
    .sheet {{ max-width: 210mm; margin: 18px auto; padding: 10mm; }}
    .voucher {{ position: relative; display: grid; grid-template-columns: 1fr 52mm; gap: 0;
                background: var(--paper); border: 1.5px solid #d8cfb8; border-radius: 14px;
                margin: 0 0 10mm 0; overflow: hidden; min-height: 72mm;
                box-shadow: 0 2px 10px rgba(0,0,0,0.06); page-break-inside: avoid; break-inside: avoid; }}
    .voucher::before {{ content: ""; position: absolute; inset: 10px; border: 1px solid #e8dcc0;
                        border-radius: 10px; pointer-events: none; }}
    .voucher-left {{ padding: 18px 22px 16px 24px; display: flex; flex-direction: column; justify-content: center; }}
    .brand {{ font: 600 12px/1.2 system-ui, -apple-system, Segoe UI, sans-serif; letter-spacing: .12em;
              text-transform: uppercase; color: var(--brand); }}
    .ribbon {{ display: inline-block; align-self: flex-start; margin: 10px 0 6px; padding: 6px 14px;
               background: linear-gradient(135deg, var(--brand), var(--brand2)); color: #fff;
               font: 700 13px/1 system-ui, -apple-system, Segoe UI, sans-serif; letter-spacing: .16em;
               text-transform: uppercase; border-radius: 3px; }}
    .occasion {{ margin-top: 10px; font-size: 28px; line-height: 1.15; color: #1f2a24; font-weight: 700; }}
    .amount {{ margin-top: 10px; font-size: 42px; line-height: 1; font-weight: 700; color: var(--brand);
               font-family: "Georgia", "Times New Roman", serif; }}
    .meta {{ margin-top: 14px; font: 600 10px/1 system-ui, -apple-system, Segoe UI, sans-serif; letter-spacing: .14em;
             text-transform: uppercase; color: var(--muted); }}
    .code {{ margin-top: 4px; font: 700 20px/1.2 ui-monospace, "SFMono-Regular", Consolas, monospace;
             letter-spacing: .12em; color: #222; }}
    .code.small {{ font-size: 11px; letter-spacing: .08em; color: #555; margin-top: 6px; text-align: center; word-break: break-all; }}
    .voucher-note {{ margin-top: 8px; font: 13px/1.4 system-ui, -apple-system, Segoe UI, sans-serif; color: #555; }}
    .foot {{ margin-top: 14px; display: flex; gap: 16px; align-items: center;
             font: 12px/1.3 system-ui, -apple-system, Segoe UI, sans-serif; color: #5a5a5a; }}
    .once {{ padding: 3px 8px; border: 1px solid #d8cfae; border-radius: 999px; color: #6a5a2a; background: #fbf6e8;
             font-weight: 600; font-size: 10px; letter-spacing: .06em; text-transform: uppercase; }}
    .voucher-right {{ border-left: 2px dashed #dccfa8; padding: 18px 18px 14px 18px; display: flex;
                      flex-direction: column; align-items: center; justify-content: center; background: #fcfaf4; }}
    .qr-wrap {{ background: #fff; padding: 8px; border: 1px solid #e6dfcf; border-radius: 8px; }}
    .qr {{ width: 38mm; height: 38mm; display: block; }}
    .qr-caption {{ margin-top: 8px; font: 600 9px/1.3 system-ui, -apple-system, Segoe UI, sans-serif;
                   letter-spacing: .1em; text-transform: uppercase; color: #666; text-align: center; }}
    .cut {{ position: absolute; left: 18px; right: 18px; bottom: -5mm; border-bottom: 1px dashed #cfc7b0; }}
    .voucher:last-child .cut {{ display: none; }}
    .empty {{ font: 16px system-ui, sans-serif; color: #555; padding: 20px; }}
    @media print {{
      body {{ background: #fff; }}
      .toolbar {{ display: none !important; }}
      .sheet {{ max-width: none; margin: 0; padding: 6mm 8mm; }}
      .voucher {{ box-shadow: none; margin-bottom: 8mm; }}
      @page {{ size: A4 portrait; margin: 8mm; }}
    }}
  </style>
</head>
<body>
  <div class="toolbar">
    <button type="button" onclick="window.print()">Drucken / Als PDF speichern</button>
    <span class="hint">{len(vouchers)} Gutschein(e) &middot; A4 &middot; im Druckdialog &quot;Als PDF speichern&quot; wählen.</span>
    <span style="flex:1"></span>
    <a href="{escape(back_url)}">Zurück zu den Gutscheinen</a>
    <a href="javascript:window.close()">Fenster schließen</a>
  </div>
  <main class="sheet">
    {cards}
  </main>
</body>
</html>"""


def redeem_voucher(session: Session, *, code: str, person: Person, redeemed_by: str | None = None) -> RedeemResult:
    """Löse einen Gutschein atomar ein und schreibe die Gutschrift ins Konto.

    Atomarität/Einmaligkeit:
    - UPDATE ... WHERE status=OFFEN stellt sicher, dass nur der erste Gewinner
      durchkommt (auch bei parallelen Requests).
    - Danach wird genau eine GUTSCHEIN-Ledger-Bewegung geschrieben; voucher_id ist
      UNIQUE in ledger_entries, womit eine Doppelgutschrift DB-seitig unmöglich ist.
    - Der Code wird pro Versuch normalisiert; unbekannt/leer -> VoucherError.
    """
    norm = normalize_code(code)
    if not norm:
        raise VoucherError("Bitte einen Gutscheincode eingeben oder scannen.")

    voucher = get_voucher_by_code(session, norm)
    if voucher is None:
        raise VoucherError("Dieser Gutscheincode ist unbekannt. Bitte Code prüfen.")

    if voucher.status != VoucherStatus.OFFEN:
        # bereits eingelöst / nicht mehr offen -> keine Buchung
        entry = _ledger_for_voucher(session, voucher)
        return RedeemResult(voucher=voucher, entry=entry, already_redeemed=True)  # type: ignore[arg-type]

    # Atomarer Claim: nur einer darf von OFFEN auf EINGELOEST wechseln.
    now = utcnow()
    updated = session.execute(
        update(Voucher)
        .where(Voucher.id == voucher.id, Voucher.status == VoucherStatus.OFFEN)
        .values(
            status=VoucherStatus.EINGELOEST,
            redeemed_at=now,
            redeemed_by_person_id=person.id,
            email_status=VoucherEmailStatus.OFFEN,
            email_sent_at=None,
            email_error=None,
            email_attempts=0,
        )
    ).rowcount

    if not updated:
        session.expire_all()
        fresh = session.get(Voucher, voucher.id)
        assert fresh is not None
        return RedeemResult(voucher=fresh, entry=_ledger_for_voucher(session, fresh), already_redeemed=True)  # type: ignore[arg-type]

    # Wir haben den Gutschein gewonnen -> jetzt die (einzige) Gutschrift buchen.
    session.expire(voucher)
    voucher = session.get(Voucher, voucher.id)
    assert voucher is not None

    account = get_or_create_account(session, person, currency=voucher.currency or "EUR")
    entry = _append_voucher_credit(session, account, voucher, person)
    session.flush()
    log.info("Gutschein %s eingelöst für Person %s (%s ct)", voucher.code, person.id, voucher.amount_cents)
    return RedeemResult(voucher=voucher, entry=entry, already_redeemed=False)


def _ledger_for_voucher(session: Session, voucher: Voucher) -> LedgerEntry | None:
    return session.execute(
        select(LedgerEntry).where(LedgerEntry.voucher_id == voucher.id)
    ).scalar_one_or_none()


def _append_voucher_credit(session: Session, account, voucher: Voucher, person: Person) -> LedgerEntry:
    """Gutschrift über den bestehenden Ledger-Append-Mechanismus."""
    # Schutz gegen Doppelbuchung auf App-Ebene (DB hat zusätzlich UNIQUE voucher_id).
    existing = _ledger_for_voucher(session, voucher)
    if existing is not None:
        return existing

    # Direkter Append wie in accounts._append, aber mit entry_type GUTSCHEIN + voucher_id.
    before = int(account.balance_cents)
    amount = int(voucher.amount_cents)
    after = before + amount
    stamp = voucher.redeemed_at or utcnow()
    label = voucher.occasion or "Gutschein"
    note = f"Gutschein {voucher.code} eingelöst ({label})"
    entry = LedgerEntry(
        account_id=account.id,
        person_id=account.person_id,
        entry_type=LedgerEntryType.GUTSCHEIN,
        amount_cents=amount,
        balance_before_cents=before,
        balance_after_cents=after,
        voucher_id=voucher.id,
        note=note,
        created_at=stamp,
    )
    session.add(entry)
    account.balance_cents = after
    account.last_entry_at = stamp
    session.flush()
    return entry


def summarize(vouchers: list[Voucher]) -> dict:
    """Zusammenfassung einer (bereits geladenen) Liste."""
    total = sum(int(v.amount_cents) for v in vouchers)
    open_count = sum(1 for v in vouchers if v.status == VoucherStatus.OFFEN)
    redeemed = sum(1 for v in vouchers if v.status == VoucherStatus.EINGELOEST)
    open_cents = sum(int(v.amount_cents) for v in vouchers if v.status == VoucherStatus.OFFEN)
    return {
        "count": len(vouchers),
        "total_cents": total,
        "open": open_count,
        "open_cents": open_cents,
        "redeemed": redeemed,
    }


def voucher_summary(session: Session) -> dict:
    """Zähler/Werte über *alle* Gutscheine (nicht nur die angezeigte Seite).

    Gelöschte Gutscheine sind physisch entfernt und fallen deshalb automatisch
    aus allen Zahlen heraus.
    """

    def scalar(stmt) -> int:
        return int(session.execute(stmt).scalar_one() or 0)

    count = scalar(select(func.count()).select_from(Voucher))
    total_cents = scalar(select(func.coalesce(func.sum(Voucher.amount_cents), 0)))
    open_count = scalar(
        select(func.count()).where(Voucher.status == VoucherStatus.OFFEN)
    )
    open_cents = scalar(
        select(func.coalesce(func.sum(Voucher.amount_cents), 0)).where(
            Voucher.status == VoucherStatus.OFFEN
        )
    )
    redeemed = scalar(
        select(func.count()).where(Voucher.status == VoucherStatus.EINGELOEST)
    )
    return {
        "count": count,
        "total_cents": total_cents,
        "open": open_count,
        "open_cents": open_cents,
        "redeemed": redeemed,
    }


def delete_voucher(session: Session, *, voucher_id: int) -> DeletedVoucher:
    """Entferne einen Gutschein endgültig – offen *oder* eingelöst.

    Bei eingelösten Gutscheinen darf eine *vorhandene* GUTSCHEIN-Bewegung nicht
    verloren gehen (``ledger_entries.voucher_id`` hat ON DELETE CASCADE). Deshalb
    wird zuerst der FK-Link gelöst und danach der Gutschein gelöscht. Die Buchung
    behält ihren Betrag, ihre Kontostände und den Gutscheincode in der Notiz –
    nur der Gutschein selbst verschwindet und fällt aus allen Zählern.

    Fehlt die Buchung bereits (z. B. weil die Person gelöscht wurde, auf deren
    Konto der Gutschein eingelöst war), gibt es nichts zu schützen. Der Gutschein
    wird dann einfach gelöscht – sonst ließe er sich nie mehr aus Gesamtwert und
    "Eingelöst" entfernen.

    Für offene Gutscheine bleibt der DELETE atomar an ``status == OFFEN``
    gebunden: gewinnt ein paralleles Einlösen, wird nicht gelöscht.
    """
    voucher = session.get(Voucher, voucher_id)
    if voucher is None:
        raise VoucherError("Gutschein nicht gefunden.")

    redeemed = voucher.status == VoucherStatus.EINGELOEST
    entry = _ledger_for_voucher(session, voucher)
    if not redeemed and entry is not None:
        raise VoucherError(
            "Für diesen Gutschein existiert bereits eine Buchung; er kann nicht als offen gelöscht werden."
        )

    deleted = DeletedVoucher(
        code=voucher.code,
        amount_cents=int(voucher.amount_cents),
        currency=voucher.currency or "EUR",
        status=voucher.status,
        person_name=(
            voucher.redeemed_by_person.full_name
            if redeemed and voucher.redeemed_by_person is not None
            else None
        ),
        entry_id=int(entry.id) if entry is not None else None,
    )

    if entry is not None:
        # Code in der Notiz sicherstellen, damit die Buchung weiter zuordenbar ist.
        note = entry.note or ""
        if voucher.code not in note:
            note = (note + " | " if note else "") + f"Gutschein {voucher.code} eingelöst"
        session.execute(
            update(LedgerEntry)
            .where(LedgerEntry.id == entry.id, LedgerEntry.voucher_id == voucher_id)
            .values(voucher_id=None, note=note)
        )

    stmt = delete(Voucher).where(Voucher.id == voucher_id)
    if not redeemed:
        stmt = stmt.where(Voucher.status == VoucherStatus.OFFEN)
    removed = session.execute(stmt).rowcount
    if removed != 1:
        raise VoucherError("Gutschein konnte nicht gelöscht werden (Status hat sich geändert).")
    # Core-DELETE umgeht den ORM-Delete; das Objekt muss aus der Identity-Map,
    # damit es nicht weiter als "vorhanden" erscheint.
    session.expunge(voucher)
    return deleted


def list_vouchers(session: Session, *, limit: int = 200) -> list[Voucher]:
    return list(
        session.execute(select(Voucher).order_by(Voucher.created_at.desc(), Voucher.id.desc()).limit(limit))
        .scalars()
    )


__all__ = [
    "DeletedVoucher",
    "RedeemResult",
    "VoucherError",
    "create_vouchers",
    "delete_voucher",
    "get_voucher_by_code",
    "list_vouchers",
    "normalize_code",
    "qr_svg_data_uri",
    "redeem_voucher",
    "render_voucher_sheet",
    "summarize",
    "voucher_payload",
    "voucher_summary",
]
