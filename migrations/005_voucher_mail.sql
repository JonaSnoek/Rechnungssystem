-- 005: Bestaetigungs-Mail beim Gutschein-Einloesen.
--
-- Die Mail ist bewusst getrennt von der Buchung: SMTP darf niemals die
-- Gutschrift oder den Status EINGELOEST kippen. Der Runner fuehrt diese
-- Migration genau einmal aus (schema_migrations).

ALTER TABLE vouchers ADD COLUMN email_status VARCHAR(20) NOT NULL DEFAULT 'OFFEN';
ALTER TABLE vouchers ADD COLUMN email_sent_at TIMESTAMP;
ALTER TABLE vouchers ADD COLUMN email_error TEXT;
ALTER TABLE vouchers ADD COLUMN email_attempts INTEGER NOT NULL DEFAULT 0;

-- Bereits eingeloeste Gutscheine aus frueheren Versionen haben keine Mail
-- bekommen. Sie werden nicht nachtraeglich als "offen" markiert, damit kein
-- ungewollter Massenversand entsteht; einzeln nachsenden bleibt moeglich.
UPDATE vouchers SET email_status = 'NICHT_GESENDET' WHERE status = 'EINGELOEST';

CREATE INDEX IF NOT EXISTS ix_vouchers_email_status
    ON vouchers (email_status, id);
