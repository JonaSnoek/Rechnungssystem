"""Zahlungserinnerungen – ausschließlich manuell ausgelöst.

Kein Scheduler, kein automatischer Versand: beide Routen, die Mails verschicken,
sind POST-only, CSRF-geschützt und erfordern Setup + Login. Der Betrag wird bei
jedem Aufruf neu aus dem Kontostand berechnet, nie aus Formulardaten übernommen.
"""

from __future__ import annotations

import logging

from flask import (
    Blueprint,
    Response,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)

from ..secrets_store import get_store
from ..security import audit, login_required, setup_required, validate_csrf
from ..services.mail_factory import build_mailer, is_email_configured
from ..services.reminders import (
    AUDIT_FAILED,
    AUDIT_SENT,
    LEVEL_LIST,
    ReminderLevel,
    build_reminder_message,
    candidate_for,
    coerce_level,
    collect_reminders,
    send_reminder,
)
from ..settings_service import Settings

log = logging.getLogger(__name__)

bp = Blueprint("reminders", __name__, url_prefix="/zahlungserinnerungen")


def _index_url():
    return url_for("reminders.index")


def _mailer(settings: Settings):
    return build_mailer(settings, get_store())


def _audit_send(candidate, level: ReminderLevel, result) -> None:
    action = AUDIT_SENT if result.ok else AUDIT_FAILED
    detail = (
        f"{candidate.name}, stufe={level.value}, betrag={candidate.due_cents} ct, "
        f"status={'ok' if result.ok else 'fehler'}, fehler={(result.error or '')[:300]}"
    )
    audit(g.db, action, target=str(candidate.person_id), detail=detail)


@bp.route("/", methods=["GET"])
@setup_required
@login_required
def index():
    """Übersicht aller offenen Beträge mit Stufenwahl und E-Mail-Vorschau."""
    db = g.db
    settings = Settings(db)
    candidates = collect_reminders(db)
    focus = candidates[0].person_id if candidates else None
    return render_template(
        "reminders/index.html",
        candidates=candidates,
        levels=LEVEL_LIST,
        focus=focus,
        currency=settings.currency,
        total_due_cents=sum(item.due_cents for item in candidates),
        mail_configured=is_email_configured(settings),
        ReminderLevel=ReminderLevel,
    )


@bp.route("/vorschau/<int:person_id>/<int:level>", methods=["GET"])
@setup_required
@login_required
def preview(person_id: int, level: int):
    """Exakt die Mail, die versendet würde – ohne zu versenden."""
    db = g.db
    candidate = candidate_for(db, person_id)
    if candidate is None:
        flash("Person nicht gefunden.", "error")
        return redirect(_index_url())
    chosen = coerce_level(level, candidate.level)
    _subject, _text, html = build_reminder_message(
        candidate, chosen, app_name=Settings(db).app_name
    )
    return Response(html, mimetype="text/html")


@bp.route("/senden", methods=["POST"])
@setup_required
@login_required
def send_many():
    """Sammelversand nur für die angekreuzten Personen."""
    validate_csrf()
    db = g.db
    settings = Settings(db)
    candidates = collect_reminders(db)
    selected = [
        (candidate, coerce_level(request.form.get(f"level_{candidate.person_id}"), candidate.level))
        for candidate in candidates
        if request.form.get(f"send_{candidate.person_id}")
    ]
    if not selected:
        flash("Bitte mindestens eine Person zum Senden auswählen.", "warning")
        return redirect(_index_url())
    if not is_email_configured(settings):
        flash("E-Mail ist nicht konfiguriert – es wurde nichts versendet.", "error")
        return redirect(_index_url())

    mailer = _mailer(settings)
    sent = 0
    errors: list[str] = []
    for candidate, level in selected:
        result = send_reminder(db, settings, candidate, level=level, mailer=mailer)
        _audit_send(candidate, level, result)
        if result.ok:
            sent += 1
        else:
            errors.append(f"{candidate.name}: {result.error or 'unbekannt'}")
    if sent:
        flash(f"{sent} Zahlungserinnerung(en) wurden versendet.", "success")
    if errors:
        flash("Fehlgeschlagen: " + "; ".join(errors[:5]), "error")
    return redirect(_index_url())


@bp.route("/<int:person_id>/senden", methods=["POST"])
@setup_required
@login_required
def send_one(person_id: int):
    """Einzelversand – auch von der Konto-Seite der Person aus."""
    validate_csrf()
    db = g.db
    settings = Settings(db)
    candidate = candidate_for(db, person_id)
    if candidate is None or candidate.due_cents <= 0:
        flash("Für diese Person ist kein Betrag offen.", "warning")
        return redirect(_index_url())
    level = coerce_level(request.form.get("level"), candidate.level)
    if not is_email_configured(settings):
        flash("E-Mail ist nicht konfiguriert – es wurde nichts versendet.", "error")
        return redirect(url_for("persons.account", person_id=person_id))

    result = send_reminder(
        db, settings, candidate, level=level, mailer=_mailer(settings)
    )
    _audit_send(candidate, level, result)
    if result.ok:
        flash(
            f"Zahlungserinnerung (Stufe {level.value}) an {candidate.email} versendet.",
            "success",
        )
    else:
        flash(f"Versand fehlgeschlagen: {result.error or 'unbekannt'}", "error")
    return redirect(url_for("persons.account", person_id=person_id))


__all__ = ["bp"]
