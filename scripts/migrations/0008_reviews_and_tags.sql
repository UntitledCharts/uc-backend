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
    'chart.tier', 'chart.review', 'chart.metadata', 'comment.delete', 'leaderboard.delete',
    'notification.send', 'staff.log', 'account.ban', 'account.delete', 'staff.manage',
    'badge.manage', 'account.hard_delete', 'role.mod', 'role.admin', 'role.superadmin'
));
