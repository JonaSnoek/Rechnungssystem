"""Gutscheine: Erstellung, Druckansicht, Einmaligkeit und Konto-Gutschrift.

Die zentralen Regeln:

* Gutscheine sind generisch (Code + Betrag + Anlass), ohne Personenbezug.
* Der QR-Code enthaelt genau den Code, der auch getippt werden kann.
* Einlösen schreibt genau eine GUTSCHEIN-Bewegung ins Konto der Person.
* Ein zweites (auch paralleles) Einlösen gutschreibt nicht erneut.
"""

from __future__ import annotations

import re

import pytest
from sqlalchemy import func, select

from app.models import (
    Account,
    AuditLog,
    LedgerEntry,
    LedgerEntryType,
    Person,
    Voucher,
    VoucherEmailStatus,
    VoucherStatus,
)
from app.services import accounts as acc
from app.services import voucher_mail as mail_svc
from app.services import vouchers as svc


@pytest.fixture()
def person(db, configured):
    return db.get(Person, configured["person_id"])


def _entries(db, person_id):
    return list(
        db.execute(
            select(LedgerEntry)
            .where(LedgerEntry.person_id == person_id)
            .order_by(LedgerEntry.id)
        ).scalars()
    )


class TestCode:
    def test_normalisiert_scan_und_tippfehler(self):
        assert svc.normalize_code(" gs xxxx xxxx xxxx ") == "GS-XXXX-XXXX-XXXX"
        assert svc.normalize_code("gs_xxxx_xxxx_xxxx") == "GS-XXXX-XXXX-XXXX"
        assert svc.normalize_code("GSXXXXXXXXXXXX") == "GS-XXXX-XXXX-XXXX"

    def test_generierte_codes_sind_eindeutig_und_kanonisch(self):
        codes = {svc.generate_code() for _ in range(50)}
        assert len(codes) == 50
        for code in codes:
            assert svc.normalize_code(code) == code
            assert re.fullmatch(r"GS-[A-Z0-9]{4}-[A-Z0-9]{4}-[A-Z0-9]{4}", code)


class TestErstellung:
    def test_erstellt_offene_gutscheine_mit_betrag(self, db):
        created = svc.create_vouchers(db, amount_cents=1250, occasion="Geburtstag", count=3)
        db.commit()

        assert len(created) == 3
        rows = list(db.execute(select(Voucher)).scalars())
        assert len(rows) == 3
        assert {v.code for v in rows} == {v.code for v in created}
        assert all(v.amount_cents == 1250 for v in rows)
        assert all(v.status == VoucherStatus.OFFEN for v in rows)
        assert all(v.occasion == "Geburtstag" for v in rows)
        assert all(v.redeemed_at is None for v in rows)

    def test_betrag_muss_positiv_sein(self, db):
        with pytest.raises(ValueError):
            svc.create_vouchers(db, amount_cents=0)
        with pytest.raises(ValueError):
            svc.create_vouchers(db, amount_cents=-1)

    def test_anzahl_ist_begrenzt(self, db):
        with pytest.raises(svc.VoucherError):
            svc.create_vouchers(db, amount_cents=100, count=0)
        with pytest.raises(svc.VoucherError):
            svc.create_vouchers(db, amount_cents=100, count=41)


class TestDruckansicht:
    def test_qr_enthaelt_den_code(self, db):
        v = svc.create_vouchers(db, amount_cents=500, occasion="Danke!")[0]
        db.commit()
        html = svc.render_voucher_sheet([v], app_name="Snack Bar")

        assert "Snack Bar" in html
        assert "Danke!" in html
        assert v.code in html
        assert "data:image/svg+xml" in html
        assert "@media print" in html
        assert "size: A4" in html
        assert "Zurück zu den Gutscheinen" in html

    def test_route_liefert_html(self, admin, db):
        codes = [v.code for v in svc.create_vouchers(db, amount_cents=700)]
        db.commit()
        r = admin.get("/gutscheine/druck", query_string={"codes": ",".join(codes)})
        assert r.status_code == 200
        body = r.get_data(as_text=True)
        assert codes[0] in body
        assert "@media print" in body


class TestEinloesen:
    def test_einloesen_schreibt_eine_gutschrift(self, db, person):
        v = svc.create_vouchers(db, amount_cents=1000, occasion="Gutschein")[0]
        db.commit()

        result = svc.redeem_voucher(db, code=v.code, person=person, redeemed_by="test")
        db.commit()

        assert result.already_redeemed is False
        fresh = db.get(Voucher, v.id)
        assert fresh.status == VoucherStatus.EINGELOEST
        assert fresh.redeemed_by_person_id == person.id
        assert fresh.redeemed_at is not None

        entries = _entries(db, person.id)
        assert len(entries) == 1
        assert entries[0].entry_type == LedgerEntryType.GUTSCHEIN
        assert entries[0].amount_cents == 1000
        assert entries[0].voucher_id == v.id
        assert acc.balance_cents(db, person.id) == 1000

    def test_zweites_einloesen_bucht_nicht_erneut(self, db, person):
        v = svc.create_vouchers(db, amount_cents=800)[0]
        db.commit()
        first = svc.redeem_voucher(db, code=v.code, person=person)
        db.commit()
        assert first.already_redeemed is False

        second = svc.redeem_voucher(db, code=svc.normalize_code(v.code), person=person)
        db.commit()
        assert second.already_redeemed is True
        assert second.entry is not None
        assert second.entry.id == first.entry.id
        assert len(_entries(db, person.id)) == 1
        assert acc.balance_cents(db, person.id) == 800

    def test_unbekannter_code_wird_abgelehnt(self, db, person):
        with pytest.raises(svc.VoucherError):
            svc.redeem_voucher(db, code="GS-AAAA-BBBB-CCCC", person=person)
        with pytest.raises(svc.VoucherError):
            svc.redeem_voucher(db, code="", person=person)

    def test_parallel_claim_schreibt_nur_einmal(self, db, person, configured):
        """Zwei Sessionen, gleicher Gutschein: nur eine gewinnt den Claim."""
        from app.db import get_session

        other = db.get(Person, configured["person_id"])
        v = svc.create_vouchers(db, amount_cents=2000)[0]
        db.commit()

        # Beide Sessionen lesen den offenen Gutschein (Simultanklick).
        s1 = get_session()
        s2 = get_session()
        v1 = s1.get(Voucher, v.id)
        v2 = s2.get(Voucher, v.id)
        assert v1.status == VoucherStatus.OFFEN and v2.status == VoucherStatus.OFFEN

        r1 = svc.redeem_voucher(s1, code=v1.code, person=s1.get(Person, person.id))
        s1.commit()
        r2 = svc.redeem_voucher(s2, code=v2.code, person=s2.get(Person, other.id))
        s2.commit()

        assert r1.already_redeemed is False
        assert r2.already_redeemed is True
        total = db.execute(
            select(func.count()).select_from(LedgerEntry).where(LedgerEntry.voucher_id == v.id)
        ).scalar_one()
        assert total == 1
        assert db.execute(
            select(func.count()).select_from(LedgerEntry).where(LedgerEntry.entry_type == LedgerEntryType.GUTSCHEIN)
        ).scalar_one() == 1


class TestBestaetigungsMail:
    def test_mail_enthaelt_alle_gutscheininfos_und_kontostand(self, db, person, mailer, configured):
        v = svc.create_vouchers(
            db, amount_cents=1250, occasion="Geburtstag", note="Aktion Sommerfest", created_by="admin"
        )[0]
        db.commit()
        result = svc.redeem_voucher(db, code=v.code, person=person)
        db.commit()
        assert result.already_redeemed is False

        send = mail_svc.send_voucher_confirmation(
            db, configured["settings"], v, mailer=mailer, retry_delay=0.0
        )
        db.commit()

        assert send.ok
        fresh = db.get(Voucher, v.id)
        assert fresh.email_status == VoucherEmailStatus.GESENDET
        assert fresh.email_sent_at is not None
        assert fresh.email_error is None
        assert fresh.email_attempts == 1

        assert len(mailer.sent) == 1
        to, subject, text = mailer.sent[0]
        assert to == person.email
        assert v.code in subject
        # alle Infos vom Gutschein ...
        assert v.code in text
        assert "12,50 €" in text
        assert "Geburtstag" in text
        assert "Aktion Sommerfest" in text
        assert "admin" in text
        # ... und der Kontostand danach
        assert "Kontostand vorher:  0,00 €" in text
        assert "Kontostand jetzt:   12,50 €" in text

    def test_mailfehler_kippt_die_gutschrift_nicht(self, db, person, mailer, configured):
        v = svc.create_vouchers(db, amount_cents=900)[0]
        db.commit()
        svc.redeem_voucher(db, code=v.code, person=person)
        db.commit()
        mailer.fail = True

        send = mail_svc.send_voucher_confirmation(
            db, configured["settings"], v, mailer=mailer, retry_delay=0.0
        )
        db.commit()

        assert not send.ok
        fresh = db.get(Voucher, v.id)
        assert fresh.email_status == VoucherEmailStatus.FEHLGESCHLAGEN
        assert fresh.email_error
        assert fresh.status == VoucherStatus.EINGELOEST
        assert acc.balance_cents(db, person.id) == 900
        assert len(_entries(db, person.id)) == 1

    def test_erneut_senden_setzt_status_und_bucht_nicht_erneut(self, db, person, mailer, configured):
        v = svc.create_vouchers(db, amount_cents=700)[0]
        db.commit()
        svc.redeem_voucher(db, code=v.code, person=person)
        db.commit()
        mailer.fail = True
        mail_svc.send_voucher_confirmation(
            db, configured["settings"], v, mailer=mailer, retry_delay=0.0
        )
        db.commit()
        assert db.get(Voucher, v.id).email_status == VoucherEmailStatus.FEHLGESCHLAGEN

        mailer.fail = False
        send = mail_svc.send_voucher_confirmation(
            db, configured["settings"], v, mailer=mailer, retry_delay=0.0
        )
        db.commit()

        assert send.ok
        assert db.get(Voucher, v.id).email_status == VoucherEmailStatus.GESENDET
        assert acc.balance_cents(db, person.id) == 700
        assert len(_entries(db, person.id)) == 1


class TestLoeschen:
    def test_offener_gutschein_wird_endgueltig_entfernt(self, db, person):
        v = svc.create_vouchers(db, amount_cents=600, occasion="Test")[0]
        db.commit()
        assert svc.voucher_summary(db)["count"] == 1

        deleted = svc.delete_voucher(db, voucher_id=v.id)
        db.commit()

        assert deleted.code == v.code
        assert deleted.amount_cents == 600
        assert db.get(Voucher, v.id) is None
        summary = svc.voucher_summary(db)
        assert summary["count"] == 0
        assert summary["total_cents"] == 0
        assert summary["open"] == 0
        assert summary["open_cents"] == 0
        with pytest.raises(svc.VoucherError):
            svc.redeem_voucher(db, code=v.code, person=person)

    def test_eingeloester_gutschein_wird_geloescht_buchung_bleibt(self, db, person):
        v = svc.create_vouchers(db, amount_cents=900, occasion="Geburtstag")[0]
        db.commit()
        svc.redeem_voucher(db, code=v.code, person=person)
        db.commit()
        assert svc.voucher_summary(db)["total_cents"] == 900

        deleted = svc.delete_voucher(db, voucher_id=v.id)
        db.commit()

        assert deleted.was_redeemed is True
        assert deleted.code == v.code
        assert deleted.entry_id is not None
        assert deleted.person_name == person.full_name
        assert db.get(Voucher, v.id) is None

        # Die Gutschrift bleibt in voller Höhe auf dem Konto ...
        assert acc.balance_cents(db, person.id) == 900
        entries = _entries(db, person.id)
        assert len(entries) == 1
        entry = entries[0]
        assert entry.entry_type == LedgerEntryType.GUTSCHEIN
        assert entry.amount_cents == 900
        assert entry.balance_before_cents == 0
        assert entry.balance_after_cents == 900
        # ... ist aber nicht mehr mit dem gelöschten Gutschein verknüpft.
        assert entry.voucher_id is None
        assert v.code in entry.note

        # Und der Gutschein zählt nicht mehr zu Gesamtwert/Eingelöst.
        summary = svc.voucher_summary(db)
        assert summary["count"] == 0
        assert summary["total_cents"] == 0
        assert summary["open"] == 0
        assert summary["redeemed"] == 0

    def test_eingeloester_gutschein_ohne_buchung_wird_geloescht(self, db, person):
        """Wurde die Person gelöscht, verschwindet auch ihre Buchung.

        Der eingelöste Gutschein muss trotzdem löschbar bleiben, sonst bliebe
        er für immer in Gesamtwert/Zähler stehen.
        """
        v = svc.create_vouchers(db, amount_cents=700)[0]
        db.commit()
        svc.redeem_voucher(db, code=v.code, person=person)
        db.commit()
        assert svc.voucher_summary(db)["count"] == 1

        db.delete(person)
        db.commit()
        db.expire_all()

        stored = db.get(Voucher, v.id)
        assert stored is not None
        assert stored.status == VoucherStatus.EINGELOEST
        assert stored.redeemed_by_person_id is None
        assert db.execute(
            select(LedgerEntry).where(LedgerEntry.voucher_id == v.id)
        ).scalar_one_or_none() is None

        deleted = svc.delete_voucher(db, voucher_id=v.id)
        db.commit()

        assert deleted.was_redeemed is True
        assert deleted.entry_id is None
        assert deleted.person_name is None
        assert db.get(Voucher, v.id) is None
        summary = svc.voucher_summary(db)
        assert summary["count"] == 0
        assert summary["total_cents"] == 0
        assert summary["redeemed"] == 0

    def test_unbekannter_gutschein(self, db):
        with pytest.raises(svc.VoucherError):
            svc.delete_voucher(db, voucher_id=999999)


class TestWeb:
    def test_index_und_neu_und_einloesen(self, admin, csrf, db, configured):
        r = admin.get("/gutscheine/")
        assert r.status_code == 200
        assert "Gutscheine" in r.get_data(as_text=True)

        r = admin.post(
            "/gutscheine/neu",
            data={
                "csrf_token": csrf("/gutscheine/"),
                "amount": "12,50",
                "occasion": "Werbung",
                "count": "1",
            },
        )
        assert r.status_code == 302
        assert "/gutscheine/druck" in r.headers["Location"]
        v = db.execute(select(Voucher)).scalar_one()
        assert v.amount_cents == 1250

        r = admin.get("/gutscheine/einloesen", query_string={"person_id": configured["person_id"]})
        assert r.status_code == 200
        body = r.get_data(as_text=True)
        assert "Gutschein einlösen" in body
        assert "js/jsqr.min.js" in body
        assert 'id="scan-start"' in body
        assert 'id="scan-status"' in body

        r = admin.post(
            "/gutscheine/einloesen",
            data={
                "csrf_token": csrf("/gutscheine/einloesen"),
                "person_id": configured["person_id"],
                "code": v.code.lower(),
            },
        )
        assert r.status_code == 200
        body = r.get_data(as_text=True)
        assert v.code in body
        assert "GUTSCHEIN" in body
        assert acc.balance_cents(db, configured["person_id"]) == 1250

        # Zweiter Submit darf nicht erneut gutschreiben.
        r = admin.post(
            "/gutscheine/einloesen",
            data={
                "csrf_token": csrf("/gutscheine/einloesen"),
                "person_id": configured["person_id"],
                "code": v.code,
            },
        )
        assert r.status_code == 200
        assert "bereits eingelöst" in r.get_data(as_text=True)
        assert acc.balance_cents(db, configured["person_id"]) == 1250

    def test_einloesen_versendet_mail_und_zeigt_status(
        self, admin, csrf, db, configured, mailer, monkeypatch
    ):
        monkeypatch.setattr(mail_svc, "_default_mailer", lambda settings: mailer)
        v = svc.create_vouchers(db, amount_cents=1100, occasion="Web-Test")[0]
        db.commit()

        r = admin.post(
            "/gutscheine/einloesen",
            data={
                "csrf_token": csrf("/gutscheine/einloesen"),
                "person_id": configured["person_id"],
                "code": v.code,
            },
        )
        body = r.get_data(as_text=True)
        assert r.status_code == 200
        assert "Bestätigung an die Person versendet" in body
        assert v.code in mailer.sent[0][1]
        # Ergebnisseite zeigt alle Gutscheininfos und Kontostand danach
        assert "Web-Test" in body
        assert "Kontostand vorher" in body
        assert "Kontostand jetzt" in body
        assert "11,00 €" in body
        db.expire_all()  # der Request nutzt eine eigene Session
        assert db.get(Voucher, v.id).email_status == VoucherEmailStatus.GESENDET

        # Die Liste zeigt den Mailstatus und bietet einen erneuten Versand an.
        html = admin.get("/gutscheine/").get_data(as_text=True)
        assert "Bestaetigung versendet" in html
        assert f"/gutscheine/{v.id}/mail-erneut-senden" in html

    def test_mail_erneut_senden_route(self, admin, csrf, db, configured, mailer, monkeypatch):
        monkeypatch.setattr(mail_svc, "_default_mailer", lambda settings: mailer)
        v = svc.create_vouchers(db, amount_cents=800)[0]
        db.commit()
        mailer.fail = True
        svc.redeem_voucher(db, code=v.code, person=db.get(Person, configured["person_id"]))
        db.commit()
        mail_svc.send_voucher_confirmation(
            db, configured["settings"], db.get(Voucher, v.id), mailer=mailer, retry_delay=0.0
        )
        db.commit()
        assert db.get(Voucher, v.id).email_status == VoucherEmailStatus.FEHLGESCHLAGEN

        mailer.fail = False
        r = admin.post(
            f"/gutscheine/{v.id}/mail-erneut-senden",
            data={"csrf_token": csrf("/gutscheine/")},
        )
        assert r.status_code == 302
        db.expire_all()  # der Request nutzt eine eigene Session
        assert db.get(Voucher, v.id).email_status == VoucherEmailStatus.GESENDET
        assert acc.balance_cents(db, configured["person_id"]) == 800
        assert len(_entries(db, configured["person_id"])) == 1

    def test_rotes_x_loescht_offene_und_eingeloeste_gutscheine(self, admin, csrf, db, configured):
        open_v = svc.create_vouchers(db, amount_cents=300, occasion="Test")[0]
        used_v = svc.create_vouchers(db, amount_cents=400, occasion="Eingelöst")[0]
        person = db.get(Person, configured["person_id"])
        svc.redeem_voucher(db, code=used_v.code, person=person)
        db.commit()

        html = admin.get("/gutscheine/").get_data(as_text=True)
        assert f"/gutscheine/{open_v.id}/loeschen" in html
        assert f"/gutscheine/{used_v.id}/loeschen" in html
        assert "Rotes X löscht Gutscheine endgültig" in html

        # Offener Gutschein: ganz weg.
        r = admin.post(
            f"/gutscheine/{open_v.id}/loeschen",
            data={"csrf_token": csrf("/gutscheine/")},
        )
        assert r.status_code == 302
        assert r.headers["Location"].endswith("/gutscheine/")
        assert db.execute(
            select(Voucher).where(Voucher.id == open_v.id)
        ).scalar_one_or_none() is None

        body = admin.get("/gutscheine/").get_data(as_text=True)
        table = body.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
        assert open_v.code not in table
        assert used_v.code in table
        assert "4,00 €" in body
        assert svc.voucher_summary(db)["count"] == 1
        assert svc.voucher_summary(db)["total_cents"] == 400

        # Eingelöster Gutschein: ebenfalls weg, Zähler auf 0, Buchung bleibt.
        r = admin.post(
            f"/gutscheine/{used_v.id}/loeschen",
            data={"csrf_token": csrf("/gutscheine/")},
        )
        assert r.status_code == 302
        assert db.execute(
            select(Voucher).where(Voucher.id == used_v.id)
        ).scalar_one_or_none() is None
        assert svc.voucher_summary(db)["count"] == 0
        assert svc.voucher_summary(db)["total_cents"] == 0
        assert svc.voucher_summary(db)["redeemed"] == 0
        assert acc.balance_cents(db, configured["person_id"]) == 400
        entries = _entries(db, configured["person_id"])
        assert len(entries) == 1
        assert entries[0].entry_type == LedgerEntryType.GUTSCHEIN
        assert entries[0].voucher_id is None

        audits = list(db.execute(
            select(AuditLog).where(AuditLog.action == "voucher.deleted").order_by(AuditLog.id)
        ).scalars())
        assert [a.target for a in audits] == [open_v.code, used_v.code]
        assert "buchung=#" in audits[1].detail

        # Gelöschte Codes sind beim Einlösen unbekannt.
        for code in (open_v.code, used_v.code):
            r = admin.post(
                "/gutscheine/einloesen",
                data={
                    "csrf_token": csrf("/gutscheine/einloesen"),
                    "person_id": configured["person_id"],
                    "code": code,
                },
            )
            assert "unbekannt" in r.get_data(as_text=True)

    def test_gutschein_nach_personenloeschung_loeschbar(self, admin, csrf, db, configured):
        """Der Nutzerfall: Person gelöscht -> Buchung weg -> Gutschein löschen."""
        person_id = configured["person_id"]
        v = svc.create_vouchers(db, amount_cents=800)[0]
        db.commit()
        svc.redeem_voucher(db, code=v.code, person=db.get(Person, person_id))
        db.commit()

        r = admin.post(
            f"/personen/{person_id}/loeschen",
            data={
                "csrf_token": csrf(f"/personen/{person_id}/bearbeiten"),
                "confirm_open": "yes",
            },
        )
        assert r.status_code == 302
        db.expire_all()
        assert db.get(Person, person_id) is None
        assert db.execute(
            select(LedgerEntry).where(LedgerEntry.voucher_id == v.id)
        ).scalar_one_or_none() is None

        r = admin.post(
            f"/gutscheine/{v.id}/loeschen",
            data={"csrf_token": csrf("/gutscheine/")},
        )
        assert r.status_code == 302
        assert db.execute(
            select(Voucher).where(Voucher.id == v.id)
        ).scalar_one_or_none() is None
        assert svc.voucher_summary(db)["count"] == 0
        assert svc.voucher_summary(db)["total_cents"] == 0

        body = admin.get("/gutscheine/").get_data(as_text=True)
        assert "Person wurde gelöscht" in body
        assert "Noch keine Gutscheine" in body
        assert f"/gutscheine/{v.id}/loeschen" not in body

    def test_alter_mailstatus_bricht_die_liste_nicht(self, admin, db, configured):
        """Regression: 'NICHT GESENDET' aus Migration 005 gab einen 500er."""
        from pathlib import Path

        from sqlalchemy import text

        from app import migrations as migrations_mod

        v = svc.create_vouchers(db, amount_cents=500)[0]
        db.commit()
        svc.redeem_voucher(db, code=v.code, person=db.get(Person, configured["person_id"]))
        db.commit()
        # Alten, ungültigen Wert direkt in die DB schreiben (wie damals Migration 005).
        db.execute(
            text("UPDATE vouchers SET email_status='NICHT GESENDET' WHERE id=:id"),
            {"id": v.id},
        )
        db.commit()

        # Die Reparatur-Migration ausführen (auf frischen Test-DBs ist sie schon
        # registriert, deshalb die SQL-Anweisungen direkt anwenden).
        path = Path(__file__).resolve().parents[1] / "migrations" / "006_voucher_mail_fix.sql"
        for stmt in migrations_mod._split_statements(path.read_text(encoding="utf-8")):
            db.execute(text(stmt))
        db.commit()

        status = db.execute(
            text("SELECT email_status FROM vouchers WHERE id=:id"), {"id": v.id}
        ).scalar_one()
        assert status == "NICHT_GESENDET"

        r = admin.get("/gutscheine/")
        assert r.status_code == 200
        assert "ohne E-Mail erfasst" in r.get_data(as_text=True)
        assert svc.voucher_summary(db)["count"] == 1

    def test_erstellen_geht_nach_loeschen_weiter(self, admin, csrf, db):
        """Regression: Löschen darf die Erstellung nicht blockieren."""
        alt = svc.create_vouchers(db, amount_cents=200)[0]
        db.commit()
        r = admin.post(
            f"/gutscheine/{alt.id}/loeschen",
            data={"csrf_token": csrf("/gutscheine/")},
        )
        assert r.status_code == 302

        r = admin.post(
            "/gutscheine/neu",
            data={
                "csrf_token": csrf("/gutscheine/"),
                "amount": "3,50",
                "occasion": "Neu nach Löschung",
                "count": "2",
            },
        )
        assert r.status_code == 302
        assert "/gutscheine/druck" in r.headers["Location"]
        db.expire_all()
        summary = svc.voucher_summary(db)
        assert summary["count"] == 2
        assert summary["total_cents"] == 700
        assert summary["open"] == 2

    def test_person_detail_hat_einloesen_link(self, admin, configured):
        r = admin.get(f"/personen/{configured['person_id']}")
        assert r.status_code == 200
        assert "/gutscheine/einloesen" in r.get_data(as_text=True)

    def test_jsqr_fallback_ist_lokal_vorhanden(self, admin):
        """Der Kamera-Scan muss auch ohne BarcodeDetector funktionieren."""
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        lib = root / "app" / "static" / "js" / "jsqr.min.js"
        license_file = root / "app" / "static" / "js" / "jsqr.LICENSE"
        assert lib.is_file()
        assert license_file.is_file()
        assert "jsQR" in lib.read_text(encoding="utf-8")
        assert "Apache License" in license_file.read_text(encoding="utf-8")

        r = admin.get("/static/js/jsqr.min.js")
        assert r.status_code == 200
        assert "jsQR" in r.get_data(as_text=True)


class TestBackup:
    def test_gutscheine_sind_im_backup_enthalten(self, db):
        from app.services import backup as bkp

        v = svc.create_vouchers(db, amount_cents=450, occasion="Backup-Test")[0]
        db.commit()
        payload = bkp.build_backup(db)
        rows = payload["data"]["vouchers"]
        assert any(row["code"] == v.code and row["amount_cents"] == 450 for row in rows)
