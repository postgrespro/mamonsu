QuerySplit = """

"""

# Security model of the bootstrap DDL (MMNS-56):
# * everything is owned by the bootstrap superuser, the monitoring user
#   gets only USAGE/SELECT/UPDATE/EXECUTE -- otherwise it could create
#   hostile objects in the mamonsu schema or attach triggers to the tables;
# * every function pins SET search_path = pg_catalog, pg_temp
#   (CVE-2018-1058);
# * every function is SECURITY INVOKER: it runs with the calling
#   user's own privileges and only reaches what that user is granted --
#   pg_monitor covers the statistics functions and views, pg_ls_waldir()
#   is natively executable by pg_monitor members (PostgreSQL 12+), and
#   the extension objects get explicit grants. No SECURITY DEFINER
#   functions are created, so a hijacked function body cannot elevate
#   the monitoring user.

CreateMamonsuUserSQL = """
DO
$do$
BEGIN
   IF NOT EXISTS (
      SELECT FROM pg_catalog.pg_roles
      WHERE rolname = '{0}') THEN
      CREATE ROLE {0} LOGIN PASSWORD '{0}';
   END IF;
END
$do$;

-- pg_monitor is granted on every bootstrap: an already existing user may
-- lack it, and the INVOKER functions need it
DO
$do$
BEGIN
   IF EXISTS (
      SELECT FROM pg_catalog.pg_roles
      WHERE rolname = 'pg_monitor')
      AND NOT EXISTS (
         SELECT FROM pg_catalog.pg_auth_members m
         JOIN pg_catalog.pg_roles r ON r.oid = m.member
         JOIN pg_catalog.pg_roles g ON g.oid = m.roleid
         WHERE r.rolname = '{0}'
           AND g.rolname = 'pg_monitor') THEN
      GRANT pg_monitor TO {0};
   END IF;
END
$do$;

-- the schema must be owned by the superuser: its owner could create
-- functions in it and shadow the system ones
DO
$do$
BEGIN
   IF NOT EXISTS (
      SELECT FROM pg_catalog.pg_namespace
      WHERE nspname = 'mamonsu') THEN
      CREATE SCHEMA mamonsu;
   END IF;
   EXECUTE pg_catalog.format(
      'ALTER SCHEMA mamonsu OWNER TO %I', current_user);
END
$do$;

REVOKE CREATE ON SCHEMA mamonsu FROM PUBLIC;

REVOKE CREATE ON SCHEMA mamonsu FROM {0};

GRANT USAGE ON SCHEMA mamonsu TO {0};
"""

CreateSchemaDefaultSQL = """
CREATE TABLE IF NOT EXISTS mamonsu.config (
  version text,
  inserted_at timestamp DEFAULT NOW()
);

-- take the table away from the monitoring user of an old bootstrap:
-- its owner could attach a trigger to it
DO
$do$
BEGIN
   EXECUTE pg_catalog.format(
      'ALTER TABLE mamonsu.config OWNER TO %I', current_user);
END
$do$;

INSERT INTO mamonsu.config(version) VALUES('{0}');

DROP TABLE IF EXISTS mamonsu.timestamp_master_{1};

CREATE TABLE mamonsu.timestamp_master_{1}(
    id int primary key,
    ts double precision,
    lsn pg_lsn
);

INSERT INTO mamonsu.timestamp_master_{1} (id) values (1);

DROP FUNCTION IF EXISTS mamonsu.timestamp_master_update();
CREATE OR REPLACE FUNCTION mamonsu.timestamp_master_update()
RETURNS void AS $$
  UPDATE mamonsu.timestamp_master_{1} SET
    ts = extract(epoch from pg_catalog.now() at time zone 'utc')::double precision,
    lsn = pg_catalog.pg_current_{4}()
  WHERE
    id = 1;
$$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;

DROP FUNCTION IF EXISTS mamonsu.timestamp_get();
CREATE OR REPLACE FUNCTION mamonsu.timestamp_get()
RETURNS double precision AS $$
  SELECT
      CASE WHEN NOT pg_catalog.pg_is_in_recovery() OR pg_catalog.pg_last_{11}() = pg_catalog.pg_last_{12}() THEN 0
      ELSE extract (epoch FROM pg_catalog.now() - coalesce(pg_catalog.pg_last_xact_replay_timestamp(), pg_catalog.to_timestamp(ts)))
      END
  FROM mamonsu.timestamp_master_{1}
  WHERE id = 1 LIMIT 1;
$$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;

DO
$do$
BEGIN
   IF (SELECT setting::integer FROM pg_catalog.pg_settings WHERE name = 'server_version_num') >= 100000 THEN
      DROP FUNCTION IF EXISTS mamonsu.count_autovacuum();
      CREATE OR REPLACE FUNCTION mamonsu.count_autovacuum()
      RETURNS BIGINT AS $$
         SELECT pg_catalog.count(*)::bigint FROM pg_catalog.pg_stat_activity
         WHERE backend_type = 'autovacuum worker'
      $$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;
   ELSE
      DROP FUNCTION IF EXISTS mamonsu.count_autovacuum();
      CREATE OR REPLACE FUNCTION mamonsu.count_autovacuum()
      RETURNS BIGINT AS $$
         SELECT pg_catalog.count(*)::bigint FROM pg_catalog.pg_stat_activity
         WHERE query LIKE '%%autovacuum%%'
         AND state <> 'idle'
         AND pid <> pg_catalog.pg_backend_pid()
      $$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;
   END IF;
END
$do$;

DO
$do$
BEGIN
   IF (SELECT setting::integer FROM pg_catalog.pg_settings WHERE name = 'server_version_num') >= 100000 THEN
      DROP FUNCTION IF EXISTS mamonsu.autovacuum_utilization();
      CREATE OR REPLACE FUNCTION mamonsu.autovacuum_utilization()
      RETURNS FLOAT AS $$
         WITH count_tb AS (
            SELECT pg_catalog.count(*)::float AS count
            FROM pg_catalog.pg_stat_activity
            WHERE backend_type = 'autovacuum worker'
         ),
         settings_tb AS (
            SELECT setting::float
            FROM pg_catalog.pg_settings
            WHERE name = 'autovacuum_max_workers'
         )
         SELECT count_tb.count*100/settings_tb.setting
         FROM count_tb, settings_tb
      $$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;
   ELSE
      DROP FUNCTION IF EXISTS mamonsu.autovacuum_utilization();
      CREATE OR REPLACE FUNCTION mamonsu.autovacuum_utilization()
      RETURNS FLOAT AS $$
         WITH count_tb AS (
            SELECT pg_catalog.count(*)::float AS count
            FROM pg_catalog.pg_stat_activity
            WHERE query LIKE '%%autovacuum%%'
            AND state <> 'idle'
            AND pid <> pg_catalog.pg_backend_pid()
         ),
         settings_tb AS (
            SELECT setting::float
            FROM pg_catalog.pg_settings
            WHERE name = 'autovacuum_max_workers'
         )
         SELECT count_tb.count*100/settings_tb.setting
         FROM count_tb, settings_tb
      $$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;
   END IF;
END
$do$;

DO
$do$
BEGIN
   IF (SELECT setting::integer FROM pg_catalog.pg_settings WHERE name = 'server_version_num') >= 100000 THEN
      DROP FUNCTION IF EXISTS mamonsu.get_connections_states();
      CREATE OR REPLACE FUNCTION mamonsu.get_connections_states()
      RETURNS TABLE(state text, waiting boolean) AS $$
         SELECT state,
                {5}
         FROM pg_catalog.pg_stat_activity
         WHERE (backend_type = 'client backend' OR backend_type = 'parallel worker')
      $$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;
   ELSE
      DROP FUNCTION IF EXISTS mamonsu.get_connections_states();
      CREATE OR REPLACE FUNCTION mamonsu.get_connections_states()
      RETURNS TABLE(state text, waiting boolean) AS $$
         SELECT state,
                {5}
         FROM pg_catalog.pg_stat_activity
         WHERE state is not null
      $$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;
   END IF;
END
$do$;

DROP FUNCTION IF EXISTS mamonsu.get_oldest_xid();
CREATE or REPLACE FUNCTION mamonsu.get_oldest_xid()
RETURNS BIGINT AS $$
    SELECT
        greatest(pg_catalog.max(pg_catalog.age(backend_xmin)),
        pg_catalog.max(pg_catalog.age(backend_xid)))::BIGINT
    FROM pg_catalog.pg_stat_activity
$$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;

DROP FUNCTION IF EXISTS mamonsu.get_oldest_transaction();
CREATE or REPLACE FUNCTION mamonsu.get_oldest_transaction()
RETURNS DOUBLE PRECISION AS $$
    SELECT
        CASE WHEN extract(epoch from pg_catalog.max(pg_catalog.now() - xact_start)) IS NOT null
              AND extract(epoch from pg_catalog.max(pg_catalog.now() - xact_start))>0
            THEN extract(epoch from pg_catalog.max(pg_catalog.now() - xact_start))
            ELSE 0
        END
    FROM pg_catalog.pg_stat_activity
    WHERE
        pid NOT IN(select pid from pg_catalog.pg_stat_replication) AND
        pid <> pg_catalog.pg_backend_pid()
$$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;

-- pg_ls_waldir() is natively executable by pg_monitor members
-- (PostgreSQL 12+), so no elevated privileges are involved
DROP FUNCTION IF EXISTS mamonsu.count_{3}_files();
CREATE OR REPLACE FUNCTION mamonsu.count_{3}_files()
RETURNS BIGINT AS $$
SELECT
    pg_catalog.COUNT(*)::BIGINT
FROM
    pg_catalog.pg_ls_waldir()
WHERE name similar to '{2}'
$$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;

DROP FUNCTION IF EXISTS mamonsu.archive_command_files();
CREATE OR REPLACE FUNCTION mamonsu.archive_command_files()
RETURNS TABLE(files_count BIGINT, files_size BIGINT) AS $$
WITH values AS (
SELECT
4096/(pg_catalog.ceil(pg_settings.setting::numeric/1024/1024)) AS segment_parts_count,
setting::bigint AS segment_size,
('x' || pg_catalog.substr(pg_stat_archiver.last_archived_wal, 9, 8))::bit(32)::int AS last_wal_div,
('x' || pg_catalog.substr(pg_stat_archiver.last_archived_wal, 17, 8))::bit(32)::int AS last_wal_mod,
CASE WHEN pg_catalog.pg_is_in_recovery() THEN NULL ELSE
('x' || pg_catalog.substr(pg_catalog.pg_{10}_name(pg_catalog.pg_current_{4}()), 9, 8))::bit(32)::int END AS current_wal_div,
CASE WHEN pg_catalog.pg_is_in_recovery() THEN NULL ELSE
('x' || pg_catalog.substr(pg_catalog.pg_{10}_name(pg_catalog.pg_current_{4}()), 17, 8))::bit(32)::int END AS current_wal_mod
FROM pg_catalog.pg_settings, pg_catalog.pg_stat_archiver
WHERE pg_settings.name = 'wal_segment_size')
SELECT greatest(coalesce((segment_parts_count - last_wal_mod) + ((current_wal_div - last_wal_div - 1) * segment_parts_count) + current_wal_mod - 1, 0), 0)::bigint AS files_count,
greatest(coalesce(((segment_parts_count - last_wal_mod) + ((current_wal_div - last_wal_div - 1) * segment_parts_count) + current_wal_mod - 1) * segment_size, 0), 0)::bigint AS files_size
FROM values
$$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;

DROP FUNCTION IF EXISTS mamonsu.archive_stat();
CREATE OR REPLACE FUNCTION mamonsu.archive_stat()
RETURNS TABLE(archived_count BIGINT, failed_count BIGINT) AS $$
SELECT archived_count, failed_count from pg_catalog.pg_stat_archiver
$$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;

DROP FUNCTION IF EXISTS mamonsu.get_sys_param(text);
CREATE OR REPLACE FUNCTION mamonsu.get_sys_param(param text)
RETURNS TABLE(SETTING TEXT) AS $$
select setting from pg_catalog.pg_settings where name = param
$$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;

DROP FUNCTION IF EXISTS mamonsu.prepared_transaction();
CREATE OR REPLACE FUNCTION mamonsu.prepared_transaction()
RETURNS TABLE(count_prepared BIGINT, oldest_prepared BIGINT) AS $$
SELECT pg_catalog.COUNT(*) AS count_prepared,
coalesce (pg_catalog.ROUND(pg_catalog.MAX(EXTRACT (EPOCH FROM (pg_catalog.now() - prepared)))),0)::bigint AS oldest_prepared
FROM pg_catalog.pg_prepared_xacts$$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;

DROP FUNCTION IF EXISTS mamonsu.count_{3}_lag_lsn();
CREATE OR REPLACE FUNCTION mamonsu.count_{3}_lag_lsn()
RETURNS TABLE(application_name TEXT, {8} total_lag BIGINT) AS $$
SELECT application_name,
       {6}
       coalesce((pg_catalog.pg_{7}_diff(pg_catalog.pg_current_{7}(), replay_{9}))::bigint, 0) AS total_lag
FROM pg_catalog.pg_stat_replication
$$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;

DROP FUNCTION IF EXISTS mamonsu.bytes_held_by_inactive_slot_on_master();
CREATE OR REPLACE FUNCTION mamonsu.bytes_held_by_inactive_slot_on_master()
RETURNS TABLE(slot_name TEXT, wal_held_bytes BIGINT) AS $$
SELECT slot_name::TEXT, coalesce((pg_catalog.pg_{7}_diff(pg_catalog.pg_current_wal_lsn(), restart_lsn))::bigint, 0) AS wal_held_bytes
FROM pg_catalog.pg_replication_slots
WHERE active = 'false'
$$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;

DROP FUNCTION IF EXISTS mamonsu.bytes_held_by_inactive_slot_on_replica();
CREATE OR REPLACE FUNCTION mamonsu.bytes_held_by_inactive_slot_on_replica()
RETURNS TABLE(slot_name TEXT, wal_held_bytes BIGINT) AS $$
SELECT slot_name::TEXT, coalesce((pg_catalog.pg_{7}_diff(pg_catalog.pg_last_wal_replay_lsn(), restart_lsn))::bigint, 0) AS wal_held_bytes
FROM pg_catalog.pg_replication_slots
WHERE active = 'false'
$$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;

"""

CreatePgBuffercacheFunctionsSQL = """
DO
$do$
DECLARE
	pg_buffercache_schema text;
BEGIN
    CREATE EXTENSION IF NOT EXISTS pg_buffercache WITH SCHEMA mamonsu;
    SELECT n.nspname INTO pg_buffercache_schema
    FROM pg_catalog.pg_extension e
    JOIN pg_catalog.pg_namespace n
    ON e.extnamespace = n.oid
    WHERE e.extname = 'pg_buffercache';
    EXECUTE 'DROP FUNCTION IF EXISTS mamonsu.buffer_cache();
CREATE OR REPLACE FUNCTION mamonsu.buffer_cache()
RETURNS TABLE(SIZE BIGINT, TWICE_USED BIGINT, DIRTY BIGINT) AS $$
SELECT
   pg_catalog.SUM(1) * (pg_catalog.current_setting(''block_size'')::int8),
   pg_catalog.SUM(CASE WHEN usagecount > 1 THEN 1 ELSE 0 END) * (pg_catalog.current_setting(''block_size'')::int8),
   pg_catalog.SUM(CASE isdirty WHEN true THEN 1 ELSE 0 END) * (pg_catalog.current_setting(''block_size'')::int8)
FROM ' || pg_buffercache_schema || '.pg_buffercache
$$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;';
END
$do$;
"""

CreateWaitSamplingFunctionsSQL = """
DO
$do$
DECLARE
    pg_type text;
	 extension_schema text;
BEGIN
   CREATE EXTENSION IF NOT EXISTS pgpro_stats WITH SCHEMA mamonsu;

   WITH tb_type AS
    (SELECT
        EXISTS (SELECT 1 FROM pg_catalog.pg_settings WHERE name = 'pgpro_version') AS has_guc,
		EXISTS (SELECT 1 FROM pg_catalog.pg_proc WHERE proname = 'pgpro_version' AND pronamespace = 'pg_catalog'::regnamespace) AS has_func)
   SELECT
      CASE
         WHEN (has_guc OR has_func) THEN 'pro' ELSE 'vanilla'
      END INTO pg_type
   FROM tb_type;

   <<functions_creation>>
   BEGIN
   IF pg_type = 'pro' THEN
      IF (SELECT EXISTS(SELECT * FROM pg_catalog.pg_extension WHERE extname = 'pgpro_stats')) THEN
         SELECT n.nspname INTO extension_schema
         FROM pg_catalog.pg_extension e
         JOIN pg_catalog.pg_namespace n
         ON e.extnamespace = n.oid
         WHERE e.extname = 'pgpro_stats';
         -- pgpro_stats read functions are callable by ordinary users
         -- (only the reset ones are superuser-only), and the monitoring
         -- user sees all statistics through its pg_monitor membership
         EXECUTE 'DROP FUNCTION IF EXISTS mamonsu.wait_sampling_all_locks();
         CREATE OR REPLACE FUNCTION mamonsu.wait_sampling_all_locks()
         RETURNS TABLE(lock_type text, count bigint) AS $$
            WITH lock_table AS (
            SELECT setoflocks.key,
                   json_data.key AS lock_type,
                   json_data.value::bigint AS count
            FROM (SELECT key, value AS locktuple
                  FROM pg_catalog.jsonb_each((SELECT wait_stats
                                   FROM ' || extension_schema || '.pgpro_stats_totals()
                                   WHERE object_type = ''cluster''))) setoflocks,
            pg_catalog.jsonb_each(setoflocks.locktuple) AS json_data)
            SELECT
                CASE
                    WHEN key = ''LWLockNamed'' THEN ''lwlock''
                    WHEN key = ''LWLockTranche'' THEN ''lwlock''
                    WHEN key = ''LWLock'' THEN ''lwlock''
                    WHEN key = ''Lock'' THEN ''hwlock''
                    WHEN key = ''BufferPin'' THEN ''buffer''
                    WHEN key = ''Extension'' THEN ''extension''
                    WHEN key = ''Client'' THEN ''client''
                    ELSE ''other''
                END,
                pg_catalog.sum(count) AS count
            FROM lock_table
            WHERE key <> ''Total''
            GROUP BY 1
            ORDER BY count DESC;
         $$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;';
         EXECUTE 'DROP FUNCTION IF EXISTS mamonsu.wait_sampling_hw_locks();
         CREATE OR REPLACE FUNCTION mamonsu.wait_sampling_hw_locks()
         RETURNS TABLE(lock_type text, count bigint) AS $$
            WITH lock_table AS (
            SELECT setoflocks.key,
                   json_data.key AS lock_type,
                   json_data.value::bigint AS count
            FROM (SELECT key, value AS locktuple
                  FROM pg_catalog.jsonb_each((SELECT wait_stats
                                   FROM ' || extension_schema || '.pgpro_stats_totals()
                                   WHERE object_type = ''cluster''))) setoflocks,
            pg_catalog.jsonb_each(setoflocks.locktuple) AS json_data)
            SELECT
                lock_type,
                pg_catalog.sum(count) AS count
            FROM lock_table
            WHERE key = ''Lock''
            GROUP BY 1
            ORDER BY count DESC;
         $$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;';
         EXECUTE 'DROP FUNCTION IF EXISTS mamonsu.wait_sampling_lw_locks();
         CREATE OR REPLACE FUNCTION mamonsu.wait_sampling_lw_locks()
         RETURNS TABLE(lock_type text, count bigint) AS $$
            WITH lock_table AS (
            SELECT setoflocks.key,
                   json_data.key AS lock_type,
                   json_data.value::bigint AS count
            FROM (SELECT key, value AS locktuple
                  FROM pg_catalog.jsonb_each((SELECT wait_stats
                                   FROM ' || extension_schema || '.pgpro_stats_totals()
                                   WHERE object_type = ''cluster''))) setoflocks,
            pg_catalog.jsonb_each(setoflocks.locktuple) AS json_data
            WHERE setoflocks.key IN (''Lock'', ''LWLock'', ''LWLockTranche'', ''LWLockNamed''))
            SELECT
                CASE
                    WHEN lock_type LIKE ''ProcArray%'' THEN ''xid''
                    WHEN lock_type LIKE ''Autovacuum%'' THEN ''autovacuum''
                    WHEN lock_type LIKE ''AutovacuumSchedule%'' THEN ''autovacuum''
                    WHEN lock_type LIKE ''WALBufMapping%'' THEN ''wal''
                    WHEN lock_type LIKE ''WALInsert%'' THEN ''wal''
                    WHEN lock_type LIKE ''WALWrite%'' THEN ''wal''
                    WHEN lock_type LIKE ''ControlFile%'' THEN ''wal''
                    WHEN lock_type = ''wal_insert'' THEN ''wal''
                    WHEN lock_type LIKE ''CLogControl%'' THEN ''clog''
                    WHEN lock_type LIKE ''CLogTruncation%'' THEN ''clog''
                    WHEN lock_type = ''clog'' THEN ''clog''
                    WHEN lock_type LIKE ''SyncRep%'' THEN ''replication''
                    WHEN lock_type LIKE ''ReplicationSlotAllocation%'' THEN ''replication''
                    WHEN lock_type LIKE ''ReplicationSlotControl%'' THEN ''replication''
                    WHEN lock_type LIKE ''ReplicationOrigin%'' THEN ''replication''
                    WHEN lock_type = ''replication_origin'' THEN ''replication''
                    WHEN lock_type = ''replication_slot_io'' THEN ''replication''
                    WHEN lock_type LIKE ''LogicalRepWorker%'' THEN ''logical_replication''
                    WHEN lock_type LIKE ''BufferContent%'' THEN ''buffer''
                    WHEN lock_type LIKE ''BufferMapping%'' THEN ''buffer''
                    WHEN lock_type = ''buffer_content'' THEN ''buffer''
                    WHEN lock_type = ''buffer_io'' THEN ''buffer''
                    WHEN lock_type = ''buffer_mapping'' THEN ''buffer''
                    ELSE ''other''
                END,
                pg_catalog.sum(count) AS count
            FROM lock_table
            GROUP BY 1
            ORDER BY count DESC;
         $$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;';
      ELSE
         EXIT functions_creation;
      END IF;
   END IF;
   END functions_creation;
END
$do$;
"""

CreateStatementsFunctionsSQL = """
DO
$do$
DECLARE
    pg_type text;
    extension_schema text;
BEGIN
   CREATE EXTENSION IF NOT EXISTS pgpro_stats WITH SCHEMA mamonsu;

   WITH tb_type AS
    (SELECT
        EXISTS (SELECT 1 FROM pg_catalog.pg_settings WHERE name = 'pgpro_version') AS has_guc,
		EXISTS (SELECT 1 FROM pg_catalog.pg_proc WHERE proname = 'pgpro_version' AND pronamespace = 'pg_catalog'::regnamespace) AS has_func)
   SELECT
      CASE
         WHEN (has_guc OR has_func) THEN 'pro' ELSE 'vanilla'
      END INTO pg_type
   FROM tb_type;

   <<functions_creation>>
   BEGIN
   IF pg_type = 'pro' THEN
      IF (SELECT EXISTS(SELECT * FROM pg_catalog.pg_extension WHERE extname = 'pgpro_stats')) THEN
         SELECT n.nspname INTO extension_schema
         FROM pg_catalog.pg_extension e
         JOIN pg_catalog.pg_namespace n
         ON e.extnamespace = n.oid
         WHERE e.extname = 'pgpro_stats';
         -- SECURITY INVOKER for the same reason as wait_sampling_*
         EXECUTE 'DROP FUNCTION IF EXISTS mamonsu.statements_pro();
                  CREATE OR REPLACE FUNCTION mamonsu.statements_pro()
                  RETURNS TABLE({columns}) AS $$
                      SELECT {metrics}
                      FROM ' || extension_schema || '.pgpro_stats_totals()
                      WHERE object_type = ''cluster'';
                  $$ LANGUAGE SQL SECURITY INVOKER SET search_path = pg_catalog, pg_temp;';
      ELSE
         EXIT functions_creation;
      END IF;
   END IF;
   END functions_creation;
END
$do$;
"""

GrantsOnDefaultSchemaSQL = """
GRANT SELECT ON TABLE mamonsu.config TO {1};

GRANT SELECT, UPDATE ON TABLE mamonsu.timestamp_master_{0} TO {1};

GRANT EXECUTE ON FUNCTION mamonsu.timestamp_master_update() TO {1};

GRANT EXECUTE ON FUNCTION mamonsu.timestamp_get() TO {1};

GRANT EXECUTE ON FUNCTION mamonsu.count_autovacuum() TO {1};

GRANT EXECUTE ON FUNCTION mamonsu.autovacuum_utilization() TO {1};

GRANT EXECUTE ON FUNCTION mamonsu.get_oldest_xid() TO {1};

GRANT EXECUTE ON FUNCTION mamonsu.get_oldest_transaction() TO {1};

GRANT EXECUTE ON FUNCTION mamonsu.count_{2}_files() TO {1};

GRANT EXECUTE ON FUNCTION mamonsu.archive_command_files() TO {1};

GRANT EXECUTE ON FUNCTION mamonsu.archive_stat() TO {1};

GRANT EXECUTE ON FUNCTION mamonsu.get_sys_param(param text) TO {1};

GRANT EXECUTE ON FUNCTION mamonsu.get_connections_states() TO {1};

GRANT EXECUTE ON FUNCTION mamonsu.prepared_transaction() TO {1};

GRANT EXECUTE ON FUNCTION mamonsu.count_{2}_lag_lsn() TO {1};

GRANT EXECUTE ON FUNCTION mamonsu.bytes_held_by_inactive_slot_on_master() TO {1};

GRANT EXECUTE ON FUNCTION mamonsu.bytes_held_by_inactive_slot_on_replica() TO {1};
"""

GrantsOnPgBuffercacheFunctionsSQL = """
-- the monitoring user reads the extension view directly, like any
-- non-superuser consumer of pg_buffercache
DO
$do$
DECLARE
    pg_buffercache_schema text;
BEGIN
   IF EXISTS (SELECT * FROM pg_catalog.pg_extension WHERE extname = 'pg_buffercache') THEN
      SELECT n.nspname INTO pg_buffercache_schema
      FROM pg_catalog.pg_extension e
      JOIN pg_catalog.pg_namespace n
      ON e.extnamespace = n.oid
      WHERE e.extname = 'pg_buffercache';
      EXECUTE pg_catalog.format('GRANT USAGE ON SCHEMA %I TO {1}', pg_buffercache_schema);
      EXECUTE pg_catalog.format('GRANT SELECT ON %I.pg_buffercache TO {1}', pg_buffercache_schema);
   END IF;
END
$do$;

GRANT EXECUTE ON FUNCTION mamonsu.buffer_cache() TO {1};
"""

GrantsOnWaitSamplingFunctionsSQL = """
-- the monitoring user reads pgpro_stats directly: its read functions are
-- callable by ordinary users, only the reset ones are superuser-only
DO
$do$
DECLARE
    extension_schema text;
BEGIN
   IF (SELECT EXISTS(SELECT * FROM pg_catalog.pg_extension WHERE extname = 'pgpro_stats')) THEN
      SELECT n.nspname INTO extension_schema
      FROM pg_catalog.pg_extension e
      JOIN pg_catalog.pg_namespace n
      ON e.extnamespace = n.oid
      WHERE e.extname = 'pgpro_stats';
      EXECUTE pg_catalog.format('GRANT USAGE ON SCHEMA %I TO {1}', extension_schema);
      EXECUTE pg_catalog.format('GRANT EXECUTE ON FUNCTION %I.pgpro_stats_totals() TO {1}', extension_schema);
   END IF;
END
$do$;

DO
$do$
BEGIN
   IF (SELECT EXISTS(SELECT proname FROM pg_catalog.pg_proc WHERE proname = 'wait_sampling_all_locks')) THEN
      EXECUTE 'GRANT EXECUTE ON FUNCTION mamonsu.wait_sampling_all_locks() TO {1};';
   END IF;
   IF (SELECT EXISTS(SELECT proname FROM pg_catalog.pg_proc WHERE proname = 'wait_sampling_hw_locks')) THEN
      EXECUTE 'GRANT EXECUTE ON FUNCTION mamonsu.wait_sampling_hw_locks() TO {1};';
   END IF;
   IF (SELECT EXISTS(SELECT proname FROM pg_catalog.pg_proc WHERE proname = 'wait_sampling_lw_locks')) THEN
      EXECUTE 'GRANT EXECUTE ON FUNCTION mamonsu.wait_sampling_lw_locks() TO {1};';
   END IF;
END
$do$;
"""

GrantsOnStatementsFunctionsSQL = """
DO
$do$
DECLARE
    extension_schema text;
BEGIN
   IF (SELECT EXISTS(SELECT * FROM pg_catalog.pg_extension WHERE extname = 'pgpro_stats')) THEN
      SELECT n.nspname INTO extension_schema
      FROM pg_catalog.pg_extension e
      JOIN pg_catalog.pg_namespace n
      ON e.extnamespace = n.oid
      WHERE e.extname = 'pgpro_stats';
      EXECUTE pg_catalog.format('GRANT USAGE ON SCHEMA %I TO {1}', extension_schema);
      EXECUTE pg_catalog.format('GRANT EXECUTE ON FUNCTION %I.pgpro_stats_totals() TO {1}', extension_schema);
   END IF;
END
$do$;

DO
$do$
BEGIN
   IF (SELECT EXISTS(SELECT proname FROM pg_catalog.pg_proc WHERE proname = 'statements_pro')) THEN
      EXECUTE 'GRANT EXECUTE ON FUNCTION mamonsu.statements_pro() TO {1};';
   END IF;
END
$do$;
"""
