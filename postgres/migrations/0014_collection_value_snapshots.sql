-- Historical collection valuations are captured as daily aggregates.
-- No card-level rows, card names, or owner labels are stored in this table.
CREATE TABLE app.collection_value_snapshots (
    snapshot_date DATE NOT NULL,
    captured_at TIMESTAMPTZ NOT NULL,
    scope TEXT NOT NULL,
    person_id BIGINT,
    total_value NUMERIC(18, 2) NOT NULL,
    card_count BIGINT NOT NULL DEFAULT 0,
    normal_count BIGINT NOT NULL DEFAULT 0,
    foil_count BIGINT NOT NULL DEFAULT 0,
    CONSTRAINT collection_value_snapshots_scope_check
        CHECK (scope IN ('combined', 'collection')),
    CONSTRAINT collection_value_snapshots_scope_person_check
        CHECK (
            (scope = 'combined' AND person_id IS NULL)
            OR (scope = 'collection' AND person_id IS NOT NULL)
        ),
    CONSTRAINT collection_value_snapshots_counts_check
        CHECK (card_count >= 0 AND normal_count >= 0 AND foil_count >= 0),
    CONSTRAINT collection_value_snapshots_person_fk
        FOREIGN KEY (person_id) REFERENCES app.people(id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX collection_value_snapshots_combined_day_uq
    ON app.collection_value_snapshots (snapshot_date)
    WHERE scope = 'combined';

CREATE UNIQUE INDEX collection_value_snapshots_collection_day_uq
    ON app.collection_value_snapshots (snapshot_date, person_id)
    WHERE scope = 'collection';

CREATE INDEX collection_value_snapshots_person_history_idx
    ON app.collection_value_snapshots (person_id, snapshot_date DESC)
    WHERE scope = 'collection';

COMMENT ON TABLE app.collection_value_snapshots IS
    'Daily aggregate collection valuations. Application history reads must scope collection rows to the authenticated account person_id; combined rows contain only the all-collections total.';

COMMENT ON COLUMN app.collection_value_snapshots.person_id IS
    'Collection owner key. Application history queries must match this to the signed-in account person_id.';
