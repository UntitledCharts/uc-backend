SET LOCAL lock_timeout = '10s';

ALTER TABLE charts ADD COLUMN custom_tags text[] DEFAULT '{}'::text[] NOT NULL;

ALTER TABLE charts ADD COLUMN revision integer DEFAULT 1 NOT NULL;

ALTER TABLE charts ADD COLUMN difficulty text;

ALTER TABLE charts ADD CONSTRAINT charts_difficulty_check CHECK (difficulty IN (
    'other', 'append', 'master', 'expert', 'hard', 'normal', 'easy'
));

ALTER TABLE charts ADD COLUMN chart_tier integer DEFAULT 0 NOT NULL;

ALTER TABLE charts ADD COLUMN notice text;

UPDATE charts SET chart_tier = 1 WHERE staff_pick;

ALTER TABLE charts DROP COLUMN staff_pick;

UPDATE charts SET custom_tags = tags, tags = '{}'::text[]
WHERE tags IS NOT NULL AND tags <> '{}'::text[];

UPDATE charts SET tags = '{}'::text[] WHERE tags IS NULL;

ALTER TABLE charts ALTER COLUMN tags SET NOT NULL;

CREATE TABLE chart_revisions (
    chart_id text NOT NULL,
    revision integer NOT NULL,
    changes text[] DEFAULT '{}'::text[] NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);

INSERT INTO chart_revisions (chart_id, revision, created_at)
SELECT id, 1, COALESCE(created_at, CURRENT_TIMESTAMP) FROM charts;

CREATE TABLE chart_reviews (
    chart_id text NOT NULL,
    revision integer NOT NULL,
    reviewer_id text NOT NULL,
    note text,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);

ALTER TABLE ONLY chart_revisions
    ADD CONSTRAINT chart_revisions_pkey PRIMARY KEY (chart_id, revision);

ALTER TABLE ONLY chart_reviews
    ADD CONSTRAINT chart_reviews_pkey PRIMARY KEY (chart_id, revision, reviewer_id);

ALTER TABLE ONLY chart_revisions
    ADD CONSTRAINT chart_revisions_chart_id_fkey FOREIGN KEY (chart_id) REFERENCES charts(id) ON DELETE CASCADE;

ALTER TABLE ONLY chart_reviews
    ADD CONSTRAINT chart_reviews_revision_fkey FOREIGN KEY (chart_id, revision) REFERENCES chart_revisions(chart_id, revision) ON DELETE CASCADE;

ALTER TABLE ONLY chart_reviews
    ADD CONSTRAINT chart_reviews_reviewer_id_fkey FOREIGN KEY (reviewer_id) REFERENCES accounts(sonolus_id) ON DELETE CASCADE;

CREATE INDEX idx_chart_reviews_reviewer ON chart_reviews USING btree (reviewer_id);

CREATE TABLE chart_visibility_changes (
    id bigint GENERATED ALWAYS AS IDENTITY NOT NULL,
    chart_id text NOT NULL,
    revision integer NOT NULL,
    kind text NOT NULL,
    previous_status text,
    status text,
    previous_publish_at timestamp with time zone,
    publish_at timestamp with time zone,
    actor_id text,
    via_admin_key boolean DEFAULT false NOT NULL,
    by_staff boolean DEFAULT false NOT NULL,
    notice text,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT chart_visibility_changes_kind_check CHECK ((kind = ANY (ARRAY['status'::text, 'schedule'::text, 'scheduled_publish'::text])))
);

ALTER TABLE ONLY chart_visibility_changes
    ADD CONSTRAINT chart_visibility_changes_pkey PRIMARY KEY (id);

ALTER TABLE ONLY chart_visibility_changes
    ADD CONSTRAINT chart_visibility_changes_chart_id_fkey FOREIGN KEY (chart_id) REFERENCES charts(id) ON DELETE CASCADE;

ALTER TABLE ONLY chart_visibility_changes
    ADD CONSTRAINT chart_visibility_changes_actor_id_fkey FOREIGN KEY (actor_id) REFERENCES accounts(sonolus_id) ON DELETE SET NULL;

CREATE INDEX idx_chart_visibility_changes_chart ON chart_visibility_changes USING btree (chart_id, created_at);

ALTER TABLE account_permissions DROP CONSTRAINT account_permissions_permission_check;

INSERT INTO account_permissions (sonolus_id, permission, granted_by, granted_at)
SELECT sonolus_id, 'chart.metadata', granted_by, granted_at FROM account_permissions
WHERE permission = 'chart.rerate'
ON CONFLICT (sonolus_id, permission) DO NOTHING;

DELETE FROM account_permissions WHERE permission = 'chart.rerate';

UPDATE account_permissions SET permission = 'chart.tier' WHERE permission = 'chart.staff_pick';

UPDATE staff_actions SET previous_value = CASE previous_value
    WHEN 'chart.rerate' THEN 'chart.metadata'
    WHEN 'chart.staff_pick' THEN 'chart.tier'
    ELSE previous_value
END
WHERE action IN ('permission_grant', 'permission_revoke')
    AND previous_value IN ('chart.rerate', 'chart.staff_pick');

UPDATE staff_actions SET new_value = CASE new_value
    WHEN 'chart.rerate' THEN 'chart.metadata'
    WHEN 'chart.staff_pick' THEN 'chart.tier'
    ELSE new_value
END
WHERE action IN ('permission_grant', 'permission_revoke')
    AND new_value IN ('chart.rerate', 'chart.staff_pick');

ALTER TABLE account_permissions ADD CONSTRAINT account_permissions_permission_check CHECK (permission IN (
    'chart.visibility', 'chart.delete', 'chart.restore', 'chart.hard_delete', 'chart.view_hidden',
    'chart.tier', 'chart.force_spotlight', 'chart.review', 'chart.metadata', 'comment.delete',
    'leaderboard.delete', 'notification.send', 'report.manage', 'staff.log', 'account.ban',
    'account.delete', 'staff.manage', 'badge.manage', 'account.hard_delete', 'resources.moderate',
    'resources.official', 'role.mod', 'role.admin', 'role.superadmin'
));

-- official ones come from the repo through scripts and have no owner, the rest belong to their uploader
CREATE TABLE resources (
    id uuid DEFAULT gen_random_uuid() PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('engine', 'skin', 'particle', 'effect')),
    name text NOT NULL CHECK (name ~ '^[A-Za-z0-9_-]{1,64}$'),
    official boolean DEFAULT false NOT NULL,
    owner_id text REFERENCES accounts(sonolus_id) ON DELETE CASCADE,
    author text,
    version integer NOT NULL,
    title text NOT NULL,
    subtitle text DEFAULT '' NOT NULL,
    description text DEFAULT '' NOT NULL,
    files jsonb NOT NULL,
    settings jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT resources_kind_name_key UNIQUE (kind, name),
    CONSTRAINT resources_owner_check CHECK (official = (owner_id IS NULL)),
    CONSTRAINT resources_author_check CHECK (official OR author IS NULL),
    CONSTRAINT resources_engine_check CHECK (official OR kind <> 'engine')
);

CREATE INDEX idx_resources_owner ON resources USING btree (owner_id);

CREATE TABLE reports (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    target_type text NOT NULL CHECK (target_type IN ('chart', 'comment', 'replay', 'resource')),
    chart_id text REFERENCES charts(id) ON DELETE CASCADE,
    comment_id integer REFERENCES comments(id) ON DELETE SET NULL,
    record_id integer REFERENCES leaderboards(id) ON DELETE SET NULL,
    resource_id uuid REFERENCES resources(id) ON DELETE SET NULL,
    reporter_id text REFERENCES accounts(sonolus_id) ON DELETE SET NULL,
    reason text,
    explanation text,
    status text DEFAULT 'open' NOT NULL CHECK (status IN ('open', 'resolved', 'dismissed')),
    resolver_id text REFERENCES accounts(sonolus_id) ON DELETE SET NULL,
    note text,
    resolved_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT reports_target_check CHECK ((target_type = 'resource') = (chart_id IS NULL))
);

CREATE INDEX idx_reports_chart ON reports USING btree (chart_id, created_at);

CREATE INDEX idx_reports_open ON reports USING btree (created_at) WHERE (status = 'open');

CREATE UNIQUE INDEX idx_reports_open_target ON reports USING btree (
    reporter_id, target_type, chart_id, COALESCE(comment_id, 0), COALESCE(record_id, 0)
) WHERE (status = 'open' AND (target_type = 'chart' OR comment_id IS NOT NULL OR record_id IS NOT NULL));

CREATE UNIQUE INDEX idx_reports_open_resource ON reports USING btree (reporter_id, resource_id)
    WHERE (status = 'open' AND resource_id IS NOT NULL);

CREATE TABLE spotlight_nominations (
    chart_id text NOT NULL REFERENCES charts(id) ON DELETE CASCADE,
    nominator_id text NOT NULL REFERENCES accounts(sonolus_id) ON DELETE CASCADE,
    removal boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    PRIMARY KEY (chart_id, removal, nominator_id)
);

CREATE INDEX idx_spotlight_nominations_nominator ON spotlight_nominations USING btree (nominator_id);

ALTER TABLE notifications ALTER COLUMN title DROP NOT NULL;
ALTER TABLE notifications ADD COLUMN template text;
ALTER TABLE notifications ADD COLUMN params jsonb DEFAULT '{}'::jsonb NOT NULL;
ALTER TABLE notifications ADD COLUMN severity text DEFAULT 'moderate' NOT NULL;

UPDATE notifications SET template = 'chart_deleted', severity = 'critical', title = NULL, content = NULL,
    params = jsonb_build_object('chart', substring(content FROM '^#CHART_DELETED\n(.*)$'))
WHERE content ~ '^#CHART_DELETED\n';

UPDATE notifications SET template = 'comment_deleted', severity = 'critical', title = NULL, content = NULL,
    params = jsonb_build_object('comment', substring(content FROM '^#COMMENT_DELETED\n(.*)$'))
WHERE content ~ '^#COMMENT_DELETED\n';

UPDATE notifications SET template = 'replay_deleted', severity = 'critical', title = NULL, content = NULL,
    params = jsonb_build_object('chart', substring(content FROM '^#LEADERBOARD_SCORE_DELETED\n(.*)$'))
WHERE content ~ '^#LEADERBOARD_SCORE_DELETED\n';

UPDATE notifications SET template = 'chart_visibility', severity = 'critical', title = NULL, content = NULL,
    params = jsonb_strip_nulls(jsonb_build_object(
        'status', (regexp_match(content, '^#CHART_VISIBILITY_CHANGED\n([^\n]*)\n([^\n]*)(?:\n(.*))?$'))[1],
        'chart', (regexp_match(content, '^#CHART_VISIBILITY_CHANGED\n([^\n]*)\n([^\n]*)(?:\n(.*))?$'))[2],
        'notice', NULLIF((regexp_match(content, '^#CHART_VISIBILITY_CHANGED\n([^\n]*)\n([^\n]*)(?:\n(.*))?$'))[3], '')
    ))
WHERE content ~ '^#CHART_VISIBILITY_CHANGED\n[^\n]*\n';

UPDATE notifications SET template = 'collaboration_invite', title = NULL, content = NULL,
    params = jsonb_build_object(
        'inviter', (regexp_match(content, '^(.*) invited you to collaborate on (.*)\.$'))[1],
        'chart', (regexp_match(content, '^(.*) invited you to collaborate on (.*)\.$'))[2]
    )
WHERE title = 'Collaboration invite' AND content ~ '^.* invited you to collaborate on .*\.$';

ALTER TABLE notifications ADD CONSTRAINT notifications_severity_check
    CHECK (severity IN ('critical', 'important', 'moderate', 'informational'));
ALTER TABLE notifications ADD CONSTRAINT notifications_title_check
    CHECK (template IS NOT NULL OR title IS NOT NULL);

CREATE INDEX idx_notifications_unread_critical ON notifications USING btree (user_id)
    WHERE (NOT COALESCE(is_read, false) AND severity = 'critical');
