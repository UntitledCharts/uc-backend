SET LOCAL lock_timeout = '10s';

DO $$
DECLARE
    missing BIGINT;
BEGIN
    SELECT count(*) INTO missing FROM charts WHERE chart_seconds IS NULL;
    IF missing > 0 THEN
        RAISE EXCEPTION '% chart(s) have no chart_seconds; measure them with scripts.backfill_chart_seconds from version 6, or delete them, before migrating', missing;
    END IF;
END $$;

ALTER TABLE charts ALTER COLUMN chart_seconds SET NOT NULL;
