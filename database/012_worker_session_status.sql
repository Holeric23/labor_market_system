ALTER TABLE collection_worker_status ADD COLUMN session_state text
    CHECK (session_state IN ('checking','connected','disconnected','error'));
ALTER TABLE collection_worker_status ADD COLUMN worker_error text;
CREATE INDEX collection_jobs_worker_activity ON collection_jobs ((status='running') DESC,started_at DESC)
    WHERE started_at IS NOT NULL;
