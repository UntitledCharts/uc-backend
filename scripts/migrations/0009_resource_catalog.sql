ALTER TABLE resources
    ADD COLUMN tags jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN aliases text[] NOT NULL DEFAULT '{}'::text[],
    ADD COLUMN storage_name text,
    DROP CONSTRAINT resources_engine_check,
    DROP CONSTRAINT resources_kind_check,
    ADD CONSTRAINT resources_official_kind_check
        CHECK (official OR kind NOT IN ('engine', 'background')),
    ADD CONSTRAINT resources_kind_check
        CHECK (kind IN ('engine', 'skin', 'particle', 'effect', 'background'));

CREATE UNIQUE INDEX idx_resources_default_engine ON resources (kind)
    WHERE kind = 'engine' AND settings -> 'is_default' = 'true'::jsonb;
