-- 004: Gutscheine (Vouchers).
--
-- Ein Gutschein ist ein generischer Wertgutschein (Code/QR, Betrag, Anlass),
-- der genau einmal eingelöst werden kann. Die Einlösung schreibt eine eigene,
-- nachvollziehbare GUTSCHEIN-Bewegung ins Guthabenkonto der Person.
--
-- Idempotenz / Einmaligkeit:
--   * code ist UNIQUE.
--   * ledger_entries.voucher_id ist UNIQUE (ein Gutschein kann hoechstens eine
--     Kontobewegung erzeugen).
--   * Die Einlösung setzt den Status atomar nur von OFFEN -> EINGELOEST.
-- Die Migration wird vom Runner nur einmal ausgeführt (schema_migrations).

CREATE TABLE IF NOT EXISTS vouchers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code VARCHAR(40) NOT NULL,
    amount_cents INTEGER NOT NULL,
    currency VARCHAR(3) NOT NULL DEFAULT 'EUR',
    occasion VARCHAR(160) NOT NULL DEFAULT '',
    note TEXT,
    status VARCHAR(20) NOT NULL DEFAULT 'OFFEN',
    created_at TIMESTAMP NOT NULL,
    created_by VARCHAR(64),
    redeemed_at TIMESTAMP,
    redeemed_by_person_id INTEGER REFERENCES persons (id) ON DELETE SET NULL,
    CONSTRAINT uq_vouchers_code UNIQUE (code),
    CONSTRAINT ck_voucher_amount_positive CHECK (amount_cents > 0)
);

CREATE INDEX IF NOT EXISTS ix_vouchers_status_created
    ON vouchers (status, created_at DESC);

CREATE INDEX IF NOT EXISTS ix_vouchers_redeemed_person
    ON vouchers (redeemed_by_person_id);

-- Verknuepfung der Kontobewegung mit dem Gutschein (eine Bewegung je Gutschein).
ALTER TABLE ledger_entries ADD COLUMN voucher_id INTEGER REFERENCES vouchers (id) ON DELETE CASCADE;
CREATE UNIQUE INDEX IF NOT EXISTS uq_ledger_voucher ON ledger_entries (voucher_id);
CREATE INDEX IF NOT EXISTS ix_ledger_voucher_id ON ledger_entries (voucher_id);
