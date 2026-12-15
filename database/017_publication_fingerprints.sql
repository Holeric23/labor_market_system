CREATE TABLE publication_fingerprints (
    content_id bigint PRIMARY KEY REFERENCES contents(id) ON DELETE CASCADE,
    fingerprint char(64) NOT NULL
);
CREATE INDEX publication_fingerprints_group ON publication_fingerprints(fingerprint,content_id);
