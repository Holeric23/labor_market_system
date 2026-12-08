CREATE TABLE access_renewal_notices (
    telegram_id bigint NOT NULL REFERENCES clients(telegram_id),
    access_until timestamptz NOT NULL,
    claimed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (telegram_id, access_until)
);

CREATE INDEX clients_expiring_access ON clients(access_until)
    WHERE status='active' AND access_until IS NOT NULL;
