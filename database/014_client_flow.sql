CREATE TABLE product_document_decisions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    telegram_id bigint NOT NULL REFERENCES clients(telegram_id),
    document_id bigint NOT NULL REFERENCES product_documents(id),
    accepted boolean NOT NULL,
    decided_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX product_document_decisions_latest
    ON product_document_decisions(telegram_id, document_id, id DESC);
CREATE TRIGGER product_document_decisions_immutable BEFORE UPDATE OR DELETE ON product_document_decisions
    FOR EACH ROW EXECUTE FUNCTION reject_history_change();

ALTER TABLE saved_filters ADD COLUMN provisional boolean NOT NULL DEFAULT false;

UPDATE client_interface_state s
SET draft_filter=f.filter_json, draft_name=f.name, editing_filter_id=f.id,
    wizard_step=NULL, awaiting=NULL
FROM saved_filters f
WHERE f.id=s.active_filter_id AND f.telegram_id=s.telegram_id AND f.deleted_at IS NULL;
UPDATE client_interface_state
SET draft_filter='{}'::jsonb, awaiting=NULL, wizard_step=NULL, editing_filter_id=NULL
WHERE active_filter_id IS NULL;

-- Older deployments tracked both navigation messages and full vacancy cards here.
UPDATE telegram_ui_messages SET message_id=NULL WHERE message_id IS NOT NULL;
