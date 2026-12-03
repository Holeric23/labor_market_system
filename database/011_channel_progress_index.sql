CREATE INDEX collection_jobs_source_recent ON collection_jobs(source_id,requested_at DESC,id DESC);
