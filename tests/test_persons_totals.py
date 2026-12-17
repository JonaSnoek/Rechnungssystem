"""Personenliste: Die Gesamtzeile zeigt den Netto-Saldo inklusive Schulden."""

from __future__ import annotations

from app.models import Person
from app.services import accounts as acc


def test_gesamtzeile_rechnet_schulden_hinein(admin, db, configured):
    mustermann = db.get(Person, configured["person_id"])
    acc.set_opening_balance(db, mustermann, 190)  # 1,90 € Guthaben

    schuldner = Person(
        first_name="Anna", last_name="Schuldnerin",
        email="anna@example.com", is_active=True,
    )
    db.add(schuldner)
    db.flush()
    acc.set_opening_balance(db, schuldner, -300)  # 3,00 € Schulden
    db.commit()

    body = admin.get("/personen/").get_data(as_text=True)

    # 1,90 € Guthaben - 3,00 € Schulden = -1,10 € Netto-Saldo.
    assert "Saldo gesamt -1,10 €" in body
    assert body.count("-1,10 €") >= 2  # Kopfzeile und Tabellenfuss
    assert "Guthaben gesamt" not in body
