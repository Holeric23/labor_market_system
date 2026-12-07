CREATE TABLE empty_vacancy_contents (
    content_id bigint PRIMARY KEY REFERENCES contents(id) ON DELETE CASCADE
);
ALTER TABLE publications ADD COLUMN unavailable_at timestamptz;
ALTER TABLE selection_items ADD COLUMN source_url text;
