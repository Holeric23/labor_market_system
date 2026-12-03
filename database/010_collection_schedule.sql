CREATE TABLE collection_schedule (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    enabled boolean,
    interval_minutes integer NOT NULL DEFAULT 60 CHECK (interval_minutes BETWEEN 1 AND 525600),
    next_run_at timestamptz
);
-- NULL keeps existing installations on their previous schedule until the owner saves.
INSERT INTO collection_schedule DEFAULT VALUES;

ALTER TABLE collection_jobs
    ADD COLUMN downloaded integer NOT NULL DEFAULT 0,
    ADD COLUMN processed integer NOT NULL DEFAULT 0,
    ADD COLUMN phase text,
    ADD COLUMN progress_at timestamptz;
