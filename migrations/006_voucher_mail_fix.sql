-- 006: Mail-Status alter Gutscheine korrigieren.
--
-- Migration 005 hatte den Wert mit Leerzeichen geschrieben ('NICHT GESENDET').
-- SQLAlchemy speichert Enum-Werte aber als Enum-Namen ('NICHT_GESENDET').
-- Beim Laden einer solchen Zeile wirft SQLAlchemy einen LookupError -> die
-- Gutscheinliste lieferte einen internen Serverfehler (500).
--
-- Die UPDATEs sind idempotent und treffen nur die betroffenen Zeilen.
UPDATE vouchers SET email_status = 'NICHT_GESENDET'
    WHERE email_status = 'NICHT GESENDET';
UPDATE vouchers SET email_status = 'OFFEN'
    WHERE email_status IS NULL OR email_status = '';
