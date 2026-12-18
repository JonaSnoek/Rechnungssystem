"""Gutschein-Verwaltung: anlegen, Liste, Druckansicht (PDF via Browserdruck)."""

from __future__ import annotations

import logging

from flask import Blueprint, Response, flash, g, redirect, render_template, request, url_for
from sqlalchemy import select

from ..models import Person, Voucher, VoucherStatus
from ..money import MoneyError, format_cents, parse_to_cents
from ..security import audit, login_required, setup_required, validate_csrf
from ..services.accounts import summary as account_summary
from ..services.voucher_mail import (
    VOUCHER_EMAIL_LABELS,
    send_voucher_confirmation,
)
from ..services.vouchers import (
    VoucherError,
    create_vouchers,
    delete_voucher,
    get_voucher_by_code,
    list_vouchers,
    normalize_code,
    redeem_voucher,
    render_voucher_sheet,
    voucher_summary,
)
from ..settings_service import Settings

log = logging.getLogger(__name__)

bp = Blueprint("vouchers", __name__, url_prefix="/gutscheine")


@bp.route("/", methods=["GET"])
@setup_required
@login_required
def index():
    db = g.db
    settings = Settings(db)
    vouchers = list_vouchers(db, limit=300)
    return render_template(
        "vouchers/index.html",
        vouchers=vouchers,
        summary=voucher_summary(db),
        email_status_labels=VOUCHER_EMAIL_LABELS,
        currency=settings.currency,
    )


@bp.route("/neu", methods=["POST"])
@setup_required
@login_required
def create():
    validate_csrf()
    db = g.db
    settings = Settings(db)
    currency = settings.currency

    raw_amount = (request.form.get("amount") or "").strip()
    occasion = (request.form.get("occasion") or "").strip()
    note = (request.form.get("note") or "").strip() or None
    count_raw = (request.form.get("count") or "1").strip()
    try:
        count = max(1, min(40, int(count_raw)))
    except ValueError:
        count = 1

    try:
        amount_cents = parse_to_cents(raw_amount, currency=currency)
    except MoneyError as exc:
        flash(str(exc), "error")
        return redirect(url_for("vouchers.index"))

    if amount_cents <= 0:
        flash("Der Gutscheinbetrag muss größer als 0 sein.", "error")
        return redirect(url_for("vouchers.index"))

    try:
        created = create_vouchers(
            db,
            amount_cents=amount_cents,
            currency=currency,
            occasion=occasion,
            note=note,
            count=count,
            created_by=(getattr(g, "admin", None).username if getattr(g, "admin", None) else None),
        )
    except (MoneyError, VoucherError) as exc:
        flash(str(exc), "error")
        return redirect(url_for("vouchers.index"))

    db.commit()
    for v in created:
        audit(db, "voucher.created", target=v.code, detail=format_cents(v.amount_cents, currency))

    ids = ",".join(str(v.id) for v in created)
    if len(created) == 1:
        flash(
            f"Gutschein {created[0].code} über {format_cents(created[0].amount_cents, currency)} wurde erstellt.",
            "success",
        )
    else:
        flash(
            f"{len(created)} Gutscheine über je {format_cents(amount_cents, currency)} wurden erstellt.",
            "success",
        )
    return redirect(url_for("vouchers.print_view", ids=ids))


@bp.route("/<int:voucher_id>/loeschen", methods=["POST"])
@setup_required
@login_required
def delete(voucher_id: int):
    """Offene *und* eingelöste Gutscheine endgültig entfernen.

    Bei eingelösten Gutscheinen bleibt die Kontobewegung erhalten – nur der
    Gutschein und damit seine Zählung verschwindet. Ist die Buchung schon mit
    der gelöschten Person verschwunden, wird der Gutschein trotzdem entfernt.
    """
    validate_csrf()
    db = g.db
    try:
        deleted = delete_voucher(db, voucher_id=voucher_id)
        db.commit()
    except VoucherError as exc:
        db.rollback()
        flash(str(exc), "error")
        return redirect(url_for("vouchers.index"))

    amount = format_cents(deleted.amount_cents, deleted.currency)
    detail = f"{deleted.amount_cents} ct {deleted.currency}, status={deleted.status.value}"
    if deleted.was_redeemed:
        if deleted.entry_id is None:
            detail += ", buchung=fehlt (Person gelöscht)"
            flash(
                f"Gutschein {deleted.code} wurde endgültig gelöscht und zählt nicht mehr mit. "
                "Die zugehörige Buchung existierte nicht mehr (Person wurde gelöscht).",
                "success",
            )
        else:
            detail += f", buchung=#{deleted.entry_id} erhalten"
            wer = f" von {deleted.person_name}" if deleted.person_name else ""
            flash(
                f"Gutschein {deleted.code} wurde endgültig gelöscht und zählt nicht mehr mit. "
                f"Die Gutschrift über {amount}{wer} bleibt auf dem Konto erhalten.",
                "success",
            )
    else:
        flash(
            f"Gutschein {deleted.code} wurde endgültig gelöscht und zählt nicht mehr mit.",
            "success",
        )
    audit(db, "voucher.deleted", target=deleted.code, detail=detail)
    return redirect(url_for("vouchers.index"))


@bp.route("/<int:voucher_id>/mail-erneut-senden", methods=["POST"])
@setup_required
@login_required
def resend_mail(voucher_id: int):
    """Bestaetigung erneut senden, ohne die Gutschrift zu beruehren."""
    validate_csrf()
    db = g.db
    settings = Settings(db)
    voucher = db.get(Voucher, voucher_id)
    if voucher is None or voucher.status != VoucherStatus.EINGELOEST:
        flash("Gutschein nicht gefunden oder noch nicht eingelöst.", "error")
        return redirect(url_for("vouchers.index"))

    result = send_voucher_confirmation(db, settings, voucher)
    audit(db, "voucher.mail_resent", target=voucher.code)
    if result.ok:
        flash(f"Bestaetigung für {voucher.code} erneut versendet.", "success")
    else:
        flash(f"Versand erneut fehlgeschlagen: {result.error}", "warning")
    return redirect(url_for("vouchers.index"))


@bp.route("/druck", methods=["GET"])
@setup_required
@login_required
def print_view():
    """Druckschöne Gutscheinansicht (A4) – im Browser als PDF speichern/drucken."""
    db = g.db
    settings = Settings(db)
    ids_raw = (request.args.get("ids") or "").strip()
    codes_raw = (request.args.get("codes") or "").strip()
    status = (request.args.get("status") or "").strip().upper()

    vouchers: list[Voucher] = []
    if ids_raw:
        wanted: list[int] = []
        for part in ids_raw.split(","):
            part = part.strip()
            if part.isdigit():
                wanted.append(int(part))
        if wanted:
            rows = list(db.execute(select(Voucher).where(Voucher.id.in_(wanted))).scalars())
            by_id = {v.id: v for v in rows}
            vouchers = [by_id[i] for i in wanted if i in by_id]
    elif codes_raw:
        for part in codes_raw.replace(";", ",").split(","):
            norm = normalize_code(part)
            if not norm:
                continue
            v = get_voucher_by_code(db, norm)
            if v is not None:
                vouchers.append(v)
    elif status == "OPEN":
        vouchers = list(
            db.execute(
                select(Voucher)
                .where(Voucher.status == VoucherStatus.OFFEN)
                .order_by(Voucher.created_at.desc(), Voucher.id.desc())
                .limit(60)
            ).scalars()
        )
    else:
        vouchers = list(
            db.execute(select(Voucher).order_by(Voucher.created_at.desc(), Voucher.id.desc()).limit(12)).scalars()
        )

    html = render_voucher_sheet(vouchers, app_name=settings.app_name, base_url=settings.app_url)
    return Response(html, mimetype="text/html; charset=utf-8")


@bp.route("/einloesen", methods=["GET", "POST"])
@setup_required
@login_required
def redeem():
    db = g.db
    settings = Settings(db)
    people = list(
        db.execute(select(Person).where(Person.is_active.is_(True)).order_by(Person.last_name, Person.first_name)).scalars()
    )
    preselect = request.args.get("person_id", type=int)
    code_prefill = normalize_code(request.args.get("code") or "")

    if request.method == "GET":
        return render_template(
            "vouchers/redeem.html",
            people=people,
            selected_person_id=preselect,
            code=code_prefill,
            currency=settings.currency,
            result=None,
        )

    validate_csrf()
    code = request.form.get("code") or ""
    person_id = request.form.get("person_id", type=int)
    person = db.get(Person, person_id) if person_id else None
    if person is None:
        flash("Bitte eine gültige Person auswählen.", "error")
        return render_template(
            "vouchers/redeem.html",
            people=people,
            selected_person_id=person_id,
            code=normalize_code(code),
            currency=settings.currency,
            result=None,
        )

    try:
        result = redeem_voucher(
            db,
            code=code,
            person=person,
            redeemed_by=(getattr(g, "admin", None).username if getattr(g, "admin", None) else None),
        )
        db.commit()
    except VoucherError as exc:
        db.rollback()
        flash(str(exc), "error")
        return render_template(
            "vouchers/redeem.html",
            people=people,
            selected_person_id=person.id,
            code=normalize_code(code),
            currency=settings.currency,
            result=None,
        )
    except Exception:
        db.rollback()
        log.exception("Fehler beim Einlösen eines Gutscheins")
        flash("Der Gutschein konnte nicht eingelöst werden. Bitte erneut versuchen.", "error")
        return render_template(
            "vouchers/redeem.html",
            people=people,
            selected_person_id=person.id,
            code=normalize_code(code),
            currency=settings.currency,
            result=None,
        )

    info = account_summary(db, person.id)
    if result.already_redeemed:
        who = result.voucher.redeemed_by_person.full_name if result.voucher.redeemed_by_person else "jemand anderem"
        when = result.voucher.redeemed_at.strftime("%d.%m.%Y %H:%M") if result.voucher.redeemed_at else "unbekannt"
        status_value = getattr(result.voucher.email_status, "value", result.voucher.email_status)
        hinweis = (
            "" if status_value == "GESENDET"
            else " Die Bestätigung kann in der Gutscheinliste erneut gesendet werden."
        )
        flash(
            f"Dieser Gutschein wurde bereits eingelöst (von {who}, {when}). Es wurde nichts erneut gebucht.{hinweis}",
            "warning",
        )
        audit(db, "voucher.redeem_rejected", target=result.voucher.code, detail=f"person={person.id} already_redeemed")
    else:
        audit(
            db,
            "voucher.redeemed",
            target=result.voucher.code,
            detail=f"person={person.id} amount={result.voucher.amount_cents}",
        )
        mail_result = send_voucher_confirmation(db, settings, result.voucher)
        basis = (
            f"Gutschein {result.voucher.code} über "
            f"{format_cents(result.voucher.amount_cents, result.voucher.currency)} "
            f"wurde eingelöst. Neuer Kontostand: "
            f"{format_cents(info['balance_cents'], settings.currency)}."
        )
        if mail_result.ok:
            flash(basis + " Bestätigung an die Person versendet.", "success")
        else:
            flash(
                basis + f" Bestätigung konnte nicht versendet werden: {mail_result.error}. "
                "Die Gutschrift bleibt gebucht; Versand später erneut möglich.",
                "warning",
            )

    return render_template(
        "vouchers/redeem.html",
        people=people,
        selected_person_id=person.id,
        code="",
        currency=settings.currency,
        result={
            "voucher": result.voucher,
            "entry": result.entry,
            "person": person,
            "info": info,
            "already": result.already_redeemed,
        },
    )
