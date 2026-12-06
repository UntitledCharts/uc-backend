SET LOCAL lock_timeout = '10s';

CREATE FUNCTION pg_temp.migrate_oauth_scopes(scopes text[]) RETURNS text[]
    LANGUAGE sql IMMUTABLE
    AS $$
    SELECT ARRAY(
        SELECT DISTINCT COALESCE(expansion.granted, stored.scope)
        FROM unnest(scopes) AS stored(scope)
        LEFT JOIN (VALUES
            ('user:edit', 'user:read'),
            ('user:edit', 'user:description'),
            ('user:edit', 'user:avatar'),
            ('user:edit', 'user:banner'),
            ('notifications:write', 'notifications:read'),
            ('notifications:write', 'notifications:mark'),
            ('notifications:write', 'notifications:delete'),
            ('notifications:write', 'notifications:chart'),
            ('chart:upload', 'chart:read'),
            ('chart:upload', 'chart:upload'),
            ('chart:edit', 'chart:read'),
            ('chart:edit', 'chart:edit'),
            ('chart:metadata', 'chart:read'),
            ('chart:metadata', 'chart:metadata'),
            ('chart:visibility', 'chart:read'),
            ('chart:visibility', 'chart:visibility'),
            ('chart:delete', 'chart:read'),
            ('chart:delete', 'chart:delete')
        ) AS expansion(scope, granted) ON expansion.scope = stored.scope
        WHERE stored.scope <> 'chart:collaborate'
        ORDER BY 1
    )
$$;

UPDATE oauth_tokens SET scopes = pg_temp.migrate_oauth_scopes(scopes)
WHERE scopes <> pg_temp.migrate_oauth_scopes(scopes);

UPDATE oauth_authorization_codes SET scopes = pg_temp.migrate_oauth_scopes(scopes)
WHERE scopes <> pg_temp.migrate_oauth_scopes(scopes);

ALTER TABLE charts ADD COLUMN storage_owner text;

ALTER TABLE charts ADD COLUMN release_announced boolean DEFAULT false NOT NULL;

ALTER TABLE charts ADD COLUMN schedule_announced boolean DEFAULT false NOT NULL;

ALTER TABLE charts ADD COLUMN release_notice_due timestamp with time zone;

UPDATE charts
SET storage_owner = COALESCE(author, ''),
    release_announced = published_at IS NOT NULL,
    schedule_announced = scheduled_publish IS NOT NULL;

ALTER TABLE charts ALTER COLUMN storage_owner SET NOT NULL;

CREATE INDEX idx_charts_handed_over ON charts USING btree (storage_owner) WHERE (storage_owner IS DISTINCT FROM author);

CREATE INDEX idx_charts_release_notice_due ON charts USING btree (release_notice_due) WHERE (release_notice_due IS NOT NULL);

ALTER TABLE accounts ADD COLUMN follower_count integer DEFAULT 0 NOT NULL;

ALTER TABLE accounts ADD COLUMN following_count integer DEFAULT 0 NOT NULL;

ALTER TABLE comments ADD COLUMN reply_to_id integer REFERENCES comments(id) ON DELETE SET NULL;

CREATE INDEX idx_comments_reply_to ON comments USING btree (reply_to_id, created_at DESC) WHERE (reply_to_id IS NOT NULL);

CREATE INDEX idx_comments_created_at ON comments USING btree (created_at);

CREATE INDEX idx_chart_likes_created_at ON chart_likes USING btree (created_at);

ALTER TABLE notifications ADD COLUMN group_key text;

ALTER TABLE notifications ADD COLUMN read_at timestamp with time zone;

CREATE UNIQUE INDEX idx_notifications_open_group ON notifications USING btree (user_id, group_key) WHERE ((group_key IS NOT NULL) AND (is_read IS NOT TRUE));

CREATE INDEX idx_notifications_social_age ON notifications USING btree (COALESCE(read_at, created_at)) WHERE (template = ANY (ARRAY['chart_comment'::text, 'comment_reply'::text, 'followed_published'::text, 'followed_scheduled'::text, 'new_follower'::text]));

CREATE TABLE account_follows (
    follower_id text NOT NULL REFERENCES accounts(sonolus_id) ON DELETE CASCADE,
    followee_id text NOT NULL REFERENCES accounts(sonolus_id) ON DELETE CASCADE,
    notify boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    PRIMARY KEY (follower_id, followee_id),
    CONSTRAINT account_follows_not_self CHECK ((follower_id <> followee_id))
);

CREATE INDEX idx_account_follows_followee ON account_follows USING btree (followee_id, created_at DESC, follower_id) INCLUDE (notify);

CREATE INDEX idx_account_follows_follower ON account_follows USING btree (follower_id, created_at DESC, followee_id) INCLUDE (notify);

CREATE TABLE account_follow_notices (
    follower_id text NOT NULL REFERENCES accounts(sonolus_id) ON DELETE CASCADE,
    followee_id text NOT NULL REFERENCES accounts(sonolus_id) ON DELETE CASCADE,
    PRIMARY KEY (follower_id, followee_id)
);

CREATE INDEX idx_account_follow_notices_followee ON account_follow_notices USING btree (followee_id);

CREATE FUNCTION update_follow_counts() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    change integer := CASE WHEN TG_OP = 'INSERT' THEN 1 ELSE -1 END;
BEGIN
    UPDATE accounts a
    SET follower_count = GREATEST(a.follower_count + change * c.followers, 0),
        following_count = GREATEST(a.following_count + change * c.following, 0)
    FROM (
        SELECT id, SUM(followers) AS followers, SUM(following) AS following FROM (
            SELECT followee_id AS id, 1 AS followers, 0 AS following FROM changed
            UNION ALL
            SELECT follower_id, 0, 1 FROM changed
        ) edges
        GROUP BY id
    ) c
    WHERE a.sonolus_id = c.id;
    RETURN NULL;
END;
$$;

CREATE TRIGGER trg_follow_counts_insert AFTER INSERT ON account_follows REFERENCING NEW TABLE AS changed FOR EACH STATEMENT EXECUTE FUNCTION update_follow_counts();

CREATE TRIGGER trg_follow_counts_delete AFTER DELETE ON account_follows REFERENCING OLD TABLE AS changed FOR EACH STATEMENT EXECUTE FUNCTION update_follow_counts();

CREATE TABLE account_blocks (
    blocker_id text NOT NULL REFERENCES accounts(sonolus_id) ON DELETE CASCADE,
    blocked_id text NOT NULL REFERENCES accounts(sonolus_id) ON DELETE CASCADE,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    PRIMARY KEY (blocker_id, blocked_id),
    CONSTRAINT account_blocks_not_self CHECK ((blocker_id <> blocked_id))
);

CREATE INDEX idx_account_blocks_blocked ON account_blocks USING btree (blocked_id);

CREATE INDEX idx_account_blocks_blocker_created ON account_blocks USING btree (blocker_id, created_at DESC);

CREATE TABLE chart_notification_mutes (
    sonolus_id text NOT NULL REFERENCES accounts(sonolus_id) ON DELETE CASCADE,
    chart_id text NOT NULL REFERENCES charts(id) ON DELETE CASCADE,
    template text NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    PRIMARY KEY (sonolus_id, chart_id, template)
);

CREATE INDEX idx_chart_notification_mutes_chart ON chart_notification_mutes USING btree (chart_id);

CREATE TABLE chart_ownership_offers (
    chart_id text NOT NULL PRIMARY KEY REFERENCES charts(id) ON DELETE CASCADE,
    from_id text NOT NULL REFERENCES accounts(sonolus_id) ON DELETE CASCADE,
    to_id text NOT NULL REFERENCES accounts(sonolus_id) ON DELETE CASCADE,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);

CREATE INDEX idx_chart_ownership_offers_to ON chart_ownership_offers USING btree (to_id);

CREATE INDEX idx_chart_ownership_offers_from ON chart_ownership_offers USING btree (from_id);

CREATE TABLE account_elevation_periods (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sonolus_id text NOT NULL REFERENCES accounts(sonolus_id) ON DELETE CASCADE,
    started_at timestamp with time zone NOT NULL,
    ended_at timestamp with time zone
);

CREATE INDEX idx_account_elevation_periods_account ON account_elevation_periods USING btree (sonolus_id, started_at);

CREATE UNIQUE INDEX idx_account_elevation_periods_open ON account_elevation_periods USING btree (sonolus_id) WHERE (ended_at IS NULL);

DO $$
DECLARE
    entry record;
    held text[] := '{}';
    current_account text := NULL;
    opened timestamptz := NULL;
BEGIN
    FOR entry IN
        SELECT s.target_id, s.action, COALESCE(s.new_value, s.previous_value) AS permission, s.created_at
        FROM staff_actions s
        JOIN accounts a ON a.sonolus_id = s.target_id
        WHERE s.action IN ('permission_grant', 'permission_revoke')
          AND s.target_type = 'account'
          AND s.created_at IS NOT NULL
        ORDER BY s.target_id, s.created_at, s.id
    LOOP
        IF current_account IS DISTINCT FROM entry.target_id THEN
            IF opened IS NOT NULL THEN
                INSERT INTO account_elevation_periods (sonolus_id, started_at, ended_at)
                VALUES (
                    current_account,
                    opened,
                    CASE WHEN EXISTS (SELECT 1 FROM account_permissions p WHERE p.sonolus_id = current_account)
                        THEN NULL ELSE CURRENT_TIMESTAMP END
                );
            END IF;
            current_account := entry.target_id;
            held := '{}';
            opened := NULL;
        END IF;
        IF entry.action = 'permission_grant' THEN
            IF opened IS NULL THEN
                opened := entry.created_at;
            END IF;
            held := array_append(array_remove(held, entry.permission), entry.permission);
        ELSE
            held := array_remove(held, entry.permission);
            IF cardinality(held) = 0 AND opened IS NOT NULL THEN
                INSERT INTO account_elevation_periods (sonolus_id, started_at, ended_at)
                VALUES (current_account, opened, entry.created_at);
                opened := NULL;
            END IF;
        END IF;
    END LOOP;
    IF opened IS NOT NULL THEN
        INSERT INTO account_elevation_periods (sonolus_id, started_at, ended_at)
        VALUES (
            current_account,
            opened,
            CASE WHEN EXISTS (SELECT 1 FROM account_permissions p WHERE p.sonolus_id = current_account)
                THEN NULL ELSE CURRENT_TIMESTAMP END
        );
    END IF;
END;
$$;

DELETE FROM account_elevation_periods e
WHERE EXISTS (SELECT 1 FROM account_permissions p WHERE p.sonolus_id = e.sonolus_id);

INSERT INTO account_elevation_periods (sonolus_id, started_at)
SELECT p.sonolus_id, LEAST(MIN(p.granted_at), MIN(a.created_at))
FROM account_permissions p
JOIN accounts a ON a.sonolus_id = p.sonolus_id
GROUP BY p.sonolus_id;

CREATE FUNCTION track_elevation_periods() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    target_id text := CASE WHEN TG_OP = 'INSERT' THEN NEW.sonolus_id ELSE OLD.sonolus_id END;
BEGIN
    PERFORM 1 FROM accounts WHERE sonolus_id = target_id FOR NO KEY UPDATE;
    IF TG_OP = 'INSERT' THEN
        INSERT INTO account_elevation_periods (sonolus_id, started_at)
        SELECT NEW.sonolus_id, CURRENT_TIMESTAMP
        WHERE EXISTS (SELECT 1 FROM accounts WHERE sonolus_id = NEW.sonolus_id)
        ON CONFLICT (sonolus_id) WHERE ended_at IS NULL DO NOTHING;
    ELSIF NOT EXISTS (SELECT 1 FROM account_permissions WHERE sonolus_id = OLD.sonolus_id) THEN
        UPDATE account_elevation_periods SET ended_at = CURRENT_TIMESTAMP
        WHERE sonolus_id = OLD.sonolus_id AND ended_at IS NULL;
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER trg_track_elevation_periods AFTER INSERT OR DELETE ON account_permissions FOR EACH ROW EXECUTE FUNCTION track_elevation_periods();

CREATE TABLE account_interest_state (
    sonolus_id text NOT NULL PRIMARY KEY REFERENCES accounts(sonolus_id) ON DELETE CASCADE,
    clock double precision DEFAULT 0 NOT NULL,
    seen double precision DEFAULT 0 NOT NULL,
    reviewed_seen double precision DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);

CREATE TABLE account_interests (
    sonolus_id text NOT NULL REFERENCES accounts(sonolus_id) ON DELETE CASCADE,
    kind text NOT NULL,
    key text NOT NULL,
    score double precision NOT NULL,
    clock double precision NOT NULL,
    PRIMARY KEY (sonolus_id, kind, key),
    CONSTRAINT account_interests_kind_check CHECK ((kind = ANY (ARRAY['tag'::text, 'level'::text, 'difficulty'::text, 'charter'::text, 'tier'::text])))
);

INSERT INTO account_interest_state (sonolus_id, clock)
SELECT sonolus_id, cardinality(recent_opened_levels)
FROM accounts
WHERE cardinality(recent_opened_levels) > 0;

INSERT INTO account_interests (sonolus_id, kind, key, score, clock)
SELECT a.sonolus_id, 'level', opened.level::text, COUNT(*), cardinality(a.recent_opened_levels)
FROM accounts a
CROSS JOIN LATERAL unnest(a.recent_opened_levels) AS opened(level)
WHERE cardinality(a.recent_opened_levels) > 0
GROUP BY a.sonolus_id, opened.level, cardinality(a.recent_opened_levels);

ALTER TABLE accounts DROP COLUMN recent_opened_levels;

CREATE TABLE site_shares (
    kind text NOT NULL,
    key text NOT NULL,
    share double precision NOT NULL,
    PRIMARY KEY (kind, key)
);

CREATE TABLE chart_related (
    chart_id text NOT NULL REFERENCES charts(id) ON DELETE CASCADE,
    related_id text NOT NULL REFERENCES charts(id) ON DELETE CASCADE,
    score double precision NOT NULL,
    PRIMARY KEY (chart_id, related_id)
);

CREATE INDEX idx_chart_related_related ON chart_related USING btree (related_id);

CREATE TABLE job_runs (
    job text NOT NULL PRIMARY KEY,
    ran_at timestamp with time zone NOT NULL
);
