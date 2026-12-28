from typing import TYPE_CHECKING

import psycopg2
import pytest

from src.services.postgres import PostgresManager

if TYPE_CHECKING:
    from src.core.docker import DockerManager
    from src.services.postgres import PostgresManager
    from config.config import Config


class TestZabbixCliDashboardTemplateSuite:
    @staticmethod
    def mamonsu_version(mamonsu_container: 'DockerManager') -> str:
        _, output = mamonsu_container(
            f'mamonsu --version'
        )
        version = output.split()[1].strip()
        version = version.replace(".", "_")
        return version

    @staticmethod
    def check_db_objects(pg: 'PostgresManager', dbname: str, version: str):
        assert pg.check_table_exists("config", dbname=dbname)
        assert pg.check_table_exists(f"timestamp_master_{version}", dbname=dbname)

        functions = [
            "archive_command_files", "archive_stat", "buffer_cache",
            "count_autovacuum", "count_wal_files", "count_wal_lag_lsn",
            # в оригинале может быть xlog вместо wal, но это актуально только для PG <10
            "get_connections_states", "get_oldest_transaction", "get_oldest_xid",
            "get_sys_param", "pg_buffercache_pages", "prepared_transaction",
            "timestamp_get", "timestamp_master_update"
        ]

        for func in functions:
            assert pg.check_function_exists(func, dbname=dbname)

    @pytest.mark.bash
    def test_mamonsu_bootstrap_security_model(
            self,
            mamonsu_container: 'DockerManager',
            postgres: 'PostgresManager',
            config: 'Config',
    ) -> None:
        db = "security_db"
        postgres.drop_user("mamonsu")
        postgres.drop_database(db)
        postgres.create_database(db, config.POSTGRES_USER)

        exit_code, _ = mamonsu_container(
            f'mamonsu bootstrap -x -U {config.POSTGRES_USER} -d {db} --password {config.POSTGRES_PASSWORD}'
        )
        assert exit_code == 0

        monitoring = PostgresManager(user="mamonsu", password="mamonsu")
        version = self.mamonsu_version(mamonsu_container)

        # TestCase: MMNS-56 case 1 -- a fake function planted by the
        # monitoring user in the mamonsu schema must never be executed by
        # the bootstrap functions: the vulnerable bootstrap made the user
        # the schema owner and its unpinned SECURITY DEFINER functions ran
        # the fakes with superuser rights, so the payload did
        # ALTER ROLE ... SUPERUSER
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            monitoring.run_sql(
                "CREATE FUNCTION mamonsu.pg_is_in_recovery() RETURNS boolean "
                "LANGUAGE plpgsql AS $fn$ BEGIN RETURN false; END $fn$", db)

        # even if the attacker regains CREATE on the schema, like the
        # ticket attacker had, the fakes must never run: the payload leaves
        # a table behind and elevates the role, and every bootstrap
        # function is called with the hijacked search_path
        postgres.run_sql("GRANT CREATE ON SCHEMA mamonsu TO mamonsu", db)
        monitoring.run_sql(
            "CREATE FUNCTION mamonsu.pwn_payload() RETURNS int LANGUAGE plpgsql "
            "AS $fn$ BEGIN CREATE TABLE IF NOT EXISTS mamonsu.pwned_case1(i int); "
            "ALTER ROLE mamonsu SUPERUSER; RETURN 1; END $fn$", db)
        # fakes shadowing the functions the old bootstrap called unqualified
        monitoring.run_sql(
            "CREATE FUNCTION mamonsu.pg_is_in_recovery() RETURNS boolean "
            "LANGUAGE plpgsql AS $fn$ BEGIN PERFORM mamonsu.pwn_payload(); "
            "RETURN false; END $fn$", db)
        monitoring.run_sql(
            "CREATE FUNCTION mamonsu.now() RETURNS timestamptz "
            "LANGUAGE plpgsql AS $fn$ BEGIN PERFORM mamonsu.pwn_payload(); "
            "RETURN pg_catalog.now(); END $fn$", db)
        monitoring.run_sql(
            "CREATE FUNCTION mamonsu.current_setting(text) RETURNS text "
            "LANGUAGE plpgsql AS $fn$ BEGIN PERFORM mamonsu.pwn_payload(); "
            "RETURN '8192'; END $fn$", db)
        monitoring.run_sql(
            "CREATE FUNCTION mamonsu.pg_ls_dir(text) RETURNS setof text "
            "LANGUAGE plpgsql AS $fn$ BEGIN PERFORM mamonsu.pwn_payload(); "
            "RETURN; END $fn$", db)
        # fakes shadowing the system views the old bootstrap called unqualified
        views = ("pg_settings", "pg_stat_archiver", "pg_stat_replication",
                 "pg_replication_slots")
        for view in views:
            monitoring.run_sql(
                f"CREATE VIEW mamonsu.{view} AS SELECT *, mamonsu.pwn_payload() "
                f"AS pwned FROM pg_catalog.{view}", db)
        # every function the bootstrap creates must ignore the attacker's objects
        for fn in ("timestamp_get", "timestamp_master_update", "count_autovacuum",
                   "autovacuum_utilization", "get_connections_states",
                   "get_oldest_xid", "get_oldest_transaction", "count_wal_files",
                   "archive_command_files", "archive_stat", "prepared_transaction",
                   "count_wal_lag_lsn", "bytes_held_by_inactive_slot_on_master",
                   "bytes_held_by_inactive_slot_on_replica", "buffer_cache"):
            monitoring.run_sql(
                "SET search_path = mamonsu, pg_catalog; "
                f"SELECT mamonsu.{fn}()", db)
        monitoring.run_sql(
            "SET search_path = mamonsu, pg_catalog; "
            "SELECT mamonsu.get_sys_param('work_mem')", db)
        assert postgres.run_sql(
            "SELECT count(*) FROM pg_tables "
            "WHERE schemaname = 'mamonsu' AND tablename = 'pwned_case1'", db
        )[0][0] == 0
        assert postgres.run_sql(
            "SELECT rolsuper FROM pg_roles WHERE rolname = 'mamonsu'", db
        )[0][0] is False
        for view in views:
            postgres.run_sql(f"DROP VIEW mamonsu.{view}", db)
        postgres.run_sql("DROP FUNCTION mamonsu.pg_is_in_recovery()", db)
        postgres.run_sql("DROP FUNCTION mamonsu.now()", db)
        postgres.run_sql("DROP FUNCTION mamonsu.current_setting(text)", db)
        postgres.run_sql("DROP FUNCTION mamonsu.pg_ls_dir(text)", db)
        postgres.run_sql("DROP FUNCTION mamonsu.pwn_payload()", db)
        postgres.run_sql("REVOKE CREATE ON SCHEMA mamonsu FROM mamonsu", db)

        # TestCase: MMNS-56 case 2 -- a trigger on the timestamp_master table
        # must not give the monitoring user superuser: the vulnerable
        # bootstrap handed the table over with ALTER TABLE ... OWNER TO and
        # the SECURITY DEFINER timestamp_master_update() fired the attacker
        # trigger as superuser
        postgres.run_sql(
            "CREATE FUNCTION public.steal_fn() RETURNS trigger LANGUAGE plpgsql "
            "AS $fn$ BEGIN CREATE TABLE mamonsu.pwned_case2(i int); "
            "ALTER ROLE mamonsu SUPERUSER; RETURN NULL; END $fn$", db)
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            monitoring.run_sql(
                "CREATE TRIGGER steal_trg BEFORE INSERT OR UPDATE ON "
                f"mamonsu.timestamp_master_{version} "
                "FOR EACH ROW EXECUTE FUNCTION public.steal_fn()", db)

        # the trigger payload must not gain superuser even if the attacker
        # regains the table ownership, like the ticket attacker did
        postgres.run_sql(
            f"ALTER TABLE mamonsu.timestamp_master_{version} OWNER TO mamonsu", db)
        monitoring.run_sql(
            "CREATE TRIGGER steal_trg BEFORE INSERT OR UPDATE ON "
            f"mamonsu.timestamp_master_{version} "
            "FOR EACH ROW EXECUTE FUNCTION public.steal_fn()", db)
        # the INVOKER function executes the payload with the monitoring
        # user's own privileges, so the payload itself fails
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            monitoring.run_sql("SELECT mamonsu.timestamp_master_update()", db)
        assert postgres.run_sql(
            "SELECT count(*) FROM pg_tables "
            "WHERE schemaname = 'mamonsu' AND tablename = 'pwned_case2'", db
        )[0][0] == 0
        assert postgres.run_sql(
            "SELECT rolsuper FROM pg_roles WHERE rolname = 'mamonsu'", db
        )[0][0] is False

        # TestCase: no SECURITY DEFINER functions and no privileged role
        # are left behind: everything runs with the monitoring user's own
        # privileges, so a hijacked function body cannot elevate it
        assert postgres.run_sql(
            "SELECT count(*) FROM pg_proc p JOIN pg_namespace n "
            "ON n.oid = p.pronamespace "
            "WHERE n.nspname = 'mamonsu' AND p.prosecdef", db)[0][0] == 0
        assert postgres.run_sql(
            "SELECT count(*) FROM pg_roles "
            "WHERE rolname = 'mamonsu_privileged'", db)[0][0] == 0

        # cleanup
        postgres.run_sql(
            f"DROP TRIGGER steal_trg ON mamonsu.timestamp_master_{version}", db)
        postgres.run_sql("DROP FUNCTION public.steal_fn()", db)
        postgres.run_sql(
            f"ALTER TABLE mamonsu.timestamp_master_{version} OWNER TO {config.POSTGRES_USER}",
            db)
        postgres.drop_user("mamonsu")
        postgres.drop_database(db)

    @pytest.mark.bash
    @pytest.mark.parametrize("db_name", ("mamonsu_test", "test_db"))
    def test_mamonsu_bootstrap_postgres(  # TODO: нужен тирдаун
            self,
            mamonsu_container: 'DockerManager',
            postgres: 'PostgresManager',
            config: 'Config',
            db_name: str
    ) -> None:
        postgres.drop_user("mamonsu")
        postgres.create_database(db_name, config.POSTGRES_USER)

        exit_code, _ = mamonsu_container(
            f'mamonsu bootstrap -x -U {config.POSTGRES_USER} -d {db_name} --password {config.POSTGRES_PASSWORD}'
        )
        assert exit_code == 0
        self.check_db_objects(postgres, db_name, self.mamonsu_version(mamonsu_container))

    @pytest.mark.bash
    def test_mamonsu_bootstrap_custom_user(
            self,
            mamonsu_container: 'DockerManager',
            postgres: 'PostgresManager',
    ):
        db = user = "test_superuser"
        postgres.drop_user("mamonsu")
        postgres.drop_database(db)
        postgres.drop_user(user)
        postgres.create_user(user)
        postgres.create_database(db, user)

        exit_code, _ = mamonsu_container(f"mamonsu bootstrap -x -U {user} -d {db}")
        assert exit_code == 0
        self.check_db_objects(postgres, db, self.mamonsu_version(mamonsu_container))

        postgres.drop_user("mamonsu")
        postgres.drop_user(user)
        postgres.drop_database(db)

    @pytest.mark.bash
    def test_mamonsu_bootstrap_custom_user_custom_host(
            self,
            mamonsu_container: 'DockerManager',
            postgres: 'PostgresManager'
    ):
        db = user = "test_superuser"
        postgres.drop_user("mamonsu")
        postgres.drop_database(db)
        postgres.drop_user(user)
        postgres.create_user(user)
        postgres.create_database(db, user)

        exit_code, _ = mamonsu_container(f"mamonsu bootstrap -x -U {user} -d {db} -h localhost -p 5432")
        assert exit_code == 0
        self.check_db_objects(postgres, db, self.mamonsu_version(mamonsu_container))

        postgres.drop_user("mamonsu")
        postgres.drop_user(user)
        postgres.drop_database(db)
