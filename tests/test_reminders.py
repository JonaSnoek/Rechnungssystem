"""Manuelle Zahlungserinnerungen: Stufen, Betrag, Vorschau und Versand."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from app.models import Account, AuditLog, LedgerEntry, Person, utcnow
from app.money import format_cents
from app.services import accounts as acc
from app.services import reminders as rem
from app.settings_service import Settings
from app.views import reminders as reminders_view


def _debt(db, book, person_id, cents, days=3):
    """Verzehr mit alter Buchung -> negativer Kontostand."""
    consumption = book(
        person_id, "Erinnerungstest", cents, at=utcnow() - timedelta(days=days)
    )
    acc.post_consumption(db, consumption)
    db.commit()
    return consumption


def _person(db, first="Anna", last="Anders", email="anna@example.com"):
    person = Person(first_name=first, last_name=last, email=email, is_active=True)
    db.add(person)
    db.commit()
    return person


class TestStufen:
    @pytest.mark.parametrize(
        "days,level",
        [
            (None, rem.ReminderLevel.FREUNDLICH),
            (0, rem.ReminderLevel.FREUNDLICH),
            (7, rem.ReminderLevel.FREUNDLICH),
            (8, rem.ReminderLevel.ERINNERUNG),
            (14, rem.ReminderLevel.ERINNERUNG),
            (15, rem.ReminderLevel.DRINGEND),
            (30, rem.ReminderLevel.DRINGEND),
            (31, rem.ReminderLevel.MAHNUNG),
            (120, rem.ReminderLevel.MAHNUNG),
        ],
    )
    def test_grenzen(self, days, level):
        assert rem.suggest_level(days) is level

    def test_alle_vier_stufen_sind_verschieden(self):
        assert len(rem.LEVEL_LIST) == 4
        assert len({item.subject for item in rem.LEVEL_LIST}) == 4
        assert len({item.accent for item in rem.LEVEL_LIST}) == 4
        assert len({item.banner for item in rem.LEVEL_LIST}) == 4

    def test_ungueltiger_formularwert_faellt_zurueck(self):
        assert (
            rem.coerce_level("99", rem.ReminderLevel.DRINGEND)
            is rem.ReminderLevel.DRINGEND
        )
        assert rem.coerce_level(None) is rem.ReminderLevel.FREUNDLICH
        assert rem.coerce_level("3") is rem.ReminderLevel.DRINGEND


class TestBerechnung:
    def test_nur_schuldner_und_alter_bestimmen_stufe(self, db, configured, book):
        pid = configured["person_id"]
        _debt(db, book, pid, 2500, days=20)
        other = _person(db)
        _debt(db, book, other.id, 1000, days=2)

        candidates = rem.collect_reminders(db)
        assert [candidate.person_id for candidate in candidates] == [pid, other.id]
        first, second = candidates
        assert first.due_cents == 2500
        assert first.balance_cents == -2500
        assert first.days_overdue == 20
        assert first.level is rem.ReminderLevel.DRINGEND
        assert second.due_cents == 1000
        assert second.level is rem.ReminderLevel.FREUNDLICH

    def test_guthaben_wird_nicht_angezeigt(self, db, configured):
        pid = configured["person_id"]
        person = db.get(Person, pid)
        acc.post_deposit(db, person, 5000, send_email=False)
        db.commit()
        assert rem.collect_reminders(db) == []
        assert rem.candidate_for(db, pid).due_cents == 0

    def test_einzahlung_teiltilgt_den_betrag(self, db, configured, book):
        pid = configured["person_id"]
        _debt(db, book, pid, 4000, days=10)
        acc.post_deposit(db, db.get(Person, pid), 1500, send_email=False)
        db.commit()
        candidate = rem.candidate_for(db, pid)
        assert candidate.balance_cents == -2500
        assert candidate.due_cents == 2500

    def test_unbekannte_person(self, db):
        assert rem.candidate_for(db, 999999) is None


class TestMail:
    def test_mail_hat_nur_betrag_und_keinen_zahlungslink(self, db, configured, book):
        pid = configured["person_id"]
        _debt(db, book, pid, 1234, days=9)
        candidate = rem.candidate_for(db, pid)
        subject, text, html = rem.build_reminder_message(
            candidate, candidate.level, app_name="Testbar"
        )

        amount = format_cents(1234, "EUR")
        assert "Testbar" in subject
        assert amount in text
        assert amount in html
        assert "Noch zu bezahlen" in html
        assert "Kontostand" in html
        assert "paypal" not in text.lower()
        assert "paypal" not in html.lower()
        assert "Rechnungsnummer" not in html

    def test_stufen_haben_eigene_texte_und_designs(self, db, configured, book):
        pid = configured["person_id"]
        _debt(db, book, pid, 2000, days=40)
        candidate = rem.candidate_for(db, pid)
        first = rem.build_reminder_message(
            candidate, rem.ReminderLevel.FREUNDLICH, app_name="Testbar"
        )
        last = rem.build_reminder_message(
            candidate, rem.ReminderLevel.MAHNUNG, app_name="Testbar"
        )
        assert first[0] != last[0]
        assert first[1] != last[1]
        assert first[2] != last[2]
        assert rem.LEVELS[rem.ReminderLevel.FREUNDLICH].accent in first[2]
        assert rem.LEVELS[rem.ReminderLevel.MAHNUNG].accent in last[2]
        assert "Letzte Mahnung" in last[2]

    def test_senden_aendert_keinen_kontostand(self, db, configured, book, mailer):
        pid = configured["person_id"]
        _debt(db, book, pid, 3000, days=5)
        candidate = rem.candidate_for(db, pid)
        settings = Settings(db)

        before = acc.balance_cents(db, pid)
        entry_count = len(db.execute(select(LedgerEntry)).scalars().all())
        result = rem.send_reminder(
            db, settings, candidate, level=rem.ReminderLevel.ERINNERUNG, mailer=mailer
        )
        assert result.ok
        assert len(mailer.sent) == 1
        assert "Zahlungserinnerung" in mailer.sent[0][1]
        assert acc.balance_cents(db, pid) == before
        assert len(db.execute(select(LedgerEntry)).scalars().all()) == entry_count

        mailer.fail = True
        failed = rem.send_reminder(
            db, settings, candidate, level=rem.ReminderLevel.MAHNUNG, mailer=mailer
        )
        assert not failed.ok
        assert acc.balance_cents(db, pid) == before

    def test_kein_offener_betrag_wird_nicht_versendet(self, db, configured, mailer):
        candidate = rem.candidate_for(db, configured["person_id"])
        result = rem.send_reminder(
            db,
            Settings(db),
            candidate,
            level=rem.ReminderLevel.FREUNDLICH,
            mailer=mailer,
        )
        assert not result.ok
        assert mailer.sent == []


class TestWeb:
    def test_uebersicht_und_vorschau(self, admin, db, configured, book, mailer):
        pid = configured["person_id"]
        _debt(db, book, pid, 2500, days=20)
        other = _person(db, "Berta", "Berg", "berta@example.com")
        acc.post_deposit(db, other, 5000, send_email=False)
        db.commit()

        body = admin.get("/zahlungserinnerungen/").get_data(as_text=True)
        assert body.count("Zahlungserinnerungen") >= 1
        assert "Max Mustermann" in body
        assert "Berta Berg" not in body
        assert format_cents(2500, "EUR") in body
        assert "Dringende Erinnerung" in body
        assert "Vier Dringlichkeitsstufen" in body

        mild = admin.get(f"/zahlungserinnerungen/vorschau/{pid}/1").get_data(as_text=True)
        hard = admin.get(f"/zahlungserinnerungen/vorschau/{pid}/4").get_data(as_text=True)
        assert "Nur eine kurze Erinnerung" in mild
        assert "Letzte Mahnung" in hard
        assert mild != hard
        assert mailer.sent == []

    def test_sammelversand_nur_ausgewaehlte(
        self, admin, csrf, db, configured, book, mailer, monkeypatch
    ):
        monkeypatch.setattr(reminders_view, "_mailer", lambda settings: mailer)
        pid = configured["person_id"]
        _debt(db, book, pid, 2500, days=20)
        other = _person(db, "Berta", "Berg", "berta@example.com")
        _debt(db, book, other.id, 1000, days=2)

        token = csrf("/zahlungserinnerungen/")
        response = admin.post(
            "/zahlungserinnerungen/senden",
            data={
                "csrf_token": token,
                f"send_{other.id}": "1",
                f"level_{other.id}": "3",
                f"send_{pid}": "",
                f"level_{pid}": "4",
            },
        )
        assert response.status_code == 302
        assert len(mailer.sent) == 1
        assert mailer.sent[0][0] == "berta@example.com"
        assert "Dringende Zahlungserinnerung" in mailer.sent[0][1]

        audit = db.execute(
            select(AuditLog).where(AuditLog.action == rem.AUDIT_SENT)
        ).scalar_one()
        assert audit.target == str(other.id)
        assert "stufe=3" in audit.detail
        assert "betrag=1000 ct" in audit.detail

        body = admin.get("/zahlungserinnerungen/").get_data(as_text=True)
        assert "1 Zahlungserinnerung(en) wurden versendet" in body
        assert "Stufe 3" in body

    def test_einzelversand_von_kontoseite(
        self, admin, csrf, db, configured, book, mailer, monkeypatch
    ):
        monkeypatch.setattr(reminders_view, "_mailer", lambda settings: mailer)
        pid = configured["person_id"]
        _debt(db, book, pid, 1800, days=9)

        body = admin.get(f"/personen/{pid}/konto").get_data(as_text=True)
        assert "Zahlungserinnerung" in body
        assert "Noch zu bezahlen" in body
        assert "E-Mail-Vorschau öffnen" in body

        response = admin.post(
            f"/zahlungserinnerungen/{pid}/senden",
            data={"csrf_token": csrf(f"/personen/{pid}/konto"), "level": "2"},
        )
        assert response.status_code == 302
        assert response.headers["Location"].endswith(f"/personen/{pid}/konto")
        assert len(mailer.sent) == 1
        assert "Zahlungserinnerung" in mailer.sent[0][1]

    def test_ohne_mail_konfiguration_wird_nichts_versendet(
        self, admin, csrf, db, configured, book, mailer, monkeypatch
    ):
        monkeypatch.setattr(reminders_view, "_mailer", lambda settings: mailer)
        pid = configured["person_id"]
        _debt(db, book, pid, 1500)
        Settings(db).set("smtp_host", "")
        db.commit()

        response = admin.post(
            f"/zahlungserinnerungen/{pid}/senden",
            data={"csrf_token": csrf("/gutscheine/"), "level": "1"},
        )
        assert response.status_code == 302
        assert mailer.sent == []
        assert "nicht konfiguriert" in admin.get(f"/personen/{pid}/konto").get_data(as_text=True)

    def test_csrf_und_nur_post(self, admin, db, app):
        response = admin.post("/zahlungserinnerungen/senden", data={})
        assert response.status_code == 400

        routes = [
            rule
            for rule in app.url_map.iter_rules()
            if rule.endpoint in {"reminders.send_many", "reminders.send_one"}
        ]
        assert len(routes) == 2
        assert all(
            "POST" in rule.methods and "GET" not in rule.methods for rule in routes
        )

    def test_kein_scheduler_automatismus(self):
        source = (
            Path(__file__).resolve().parents[1] / "app" / "scheduler.py"
        ).read_text(encoding="utf-8").lower()
        assert "reminder" not in source
        assert "erinnerung" not in source
