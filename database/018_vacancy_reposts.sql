CREATE TABLE vacancy_groups (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY
);

-- Group membership and original dates survive removal of raw posts.
CREATE TABLE vacancy_publication_members (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    group_id bigint NOT NULL REFERENCES vacancy_groups(id),
    publication_id bigint REFERENCES publications(id) ON DELETE SET NULL,
    content_id bigint REFERENCES contents(id) ON DELETE SET NULL,
    url text NOT NULL,
    text_sha256 char(64) NOT NULL,
    fingerprint char(64) NOT NULL,
    published_at timestamptz,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    telegram_key text,
    forwarded_from text,
    forwarded_at timestamptz,
    reason text NOT NULL,
    UNIQUE(url,text_sha256)
);
CREATE INDEX vacancy_members_fingerprint ON vacancy_publication_members(fingerprint,group_id);
CREATE INDEX vacancy_members_group ON vacancy_publication_members(group_id,
    (CASE WHEN forwarded_from IS NULL THEN published_at ELSE forwarded_at END),
    (forwarded_from IS NOT NULL),first_seen_at,id);
CREATE INDEX vacancy_members_result ON vacancy_publication_members(publication_id,content_id);
CREATE INDEX vacancy_members_content ON vacancy_publication_members(content_id);

CREATE VIEW vacancy_group_origins AS
SELECT DISTINCT ON (group_id) group_id,id AS member_id,
    CASE WHEN forwarded_from IS NULL THEN url END AS original_url,
    forwarded_from AS required_original,
    COALESCE(CASE WHEN forwarded_from IS NULL THEN published_at ELSE forwarded_at END,first_seen_at) AS vacancy_date,
    CASE WHEN forwarded_from IS NULL THEN published_at ELSE forwarded_at END AS original_date
FROM vacancy_publication_members
ORDER BY group_id,(CASE WHEN forwarded_from IS NULL THEN published_at ELSE forwarded_at END) NULLS LAST,
    (forwarded_from IS NOT NULL),first_seen_at,id;

CREATE TABLE vacancy_group_actions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    actor_id bigint NOT NULL REFERENCES staff(telegram_id),
    action text NOT NULL CHECK(action IN ('merge','split')),
    old_group_id bigint NOT NULL REFERENCES vacancy_groups(id),
    new_group_id bigint NOT NULL REFERENCES vacancy_groups(id),
    member_id bigint REFERENCES vacancy_publication_members(id),
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Store the delivered group history even if old selection items are pruned.
CREATE TABLE vacancy_selection_members (
    selection_id uuid NOT NULL REFERENCES selections(id) ON DELETE CASCADE,
    member_id bigint NOT NULL REFERENCES vacancy_publication_members(id),
    PRIMARY KEY (selection_id,member_id)
);
CREATE INDEX vacancy_selection_members_member ON vacancy_selection_members(member_id,selection_id);
ALTER TABLE selection_items DROP CONSTRAINT selection_items_selection_id_content_id_key;

ALTER TABLE collection_staged_publications
    ADD COLUMN telegram_key text,
    ADD COLUMN forwarded_from text,
    ADD COLUMN forwarded_at timestamptz;
