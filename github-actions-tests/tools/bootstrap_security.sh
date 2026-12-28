#!/bin/sh

# 'mamonsu bootstrap' security testing (MMNS-56)
# The monitoring user must not be able to gain superuser through the
# bootstrap objects.

# Requirements:
# - superuser for psql commands;
# - trust method for all users in pg_hba;

echo && echo
echo "================================================================================================================="
echo "---> Test MAMONSU BOOTSTRAP tool security"
echo && echo

MAMONSU_FULL_VER=`mamonsu --version`
IFS=' ' read -ra MAMONSU_VERSION_ARRAY <<<$MAMONSU_FULL_VER
export MAMONSU_VERSION=${MAMONSU_VERSION_ARRAY[1]}

export PGSUPERUSER=postgres
export PSQL="psql -U $PGSUPERUSER"
WHOAMI=`whoami`
if [[ "$WHOAMI" != "postgres" ]]
then
  $PSQL -U postgres -c "CREATE USER $WHOAMI SUPERUSER" | true
  $PSQL -U postgres -c "CREATE DATABASE $WHOAMI OWNER $WHOAMI" | true
  export PGSUPERUSER=$WHOAMI
  export PSQL="psql -U $PGSUPERUSER"
fi
echo "PGSUPERUSER=$PGSUPERUSER"
echo "PSQL=$PSQL"

function pg_drop_user() {
  PG_USER=$1
  echo "-------- drop $PG_USER"
  USER_EXISTS=`$PSQL -c "SELECT 1 FROM pg_user WHERE usename = '$PG_USER'"  -t -A`
  if [[ $USER_EXISTS ]]
  then
    DBS=`psql -c "SELECT datname FROM pg_database WHERE datname NOT IN ('template0','template1')" -t -A`

    for DB in $DBS
    do
      $PSQL -d $DB -c "REASSIGN OWNED BY $PG_USER TO $PGSUPERUSER"
      $PSQL -d $DB -c "DROP OWNED BY $PG_USER"
    done

    $PSQL -c "DROP USER $PG_USER"
  else
      echo "user $PG_USER does not exist"
  fi
}

echo && echo "------> mamonsu bootstrap -x -U postgres -d mamonsu_test_db"
# prepare
pg_drop_user mamonsu
# test
mamonsu bootstrap -x -U postgres -d mamonsu_test_db

# run security checks against the freshly bootstrapped schema
MAMONSU_USER=mamonsu
MAMONSU_DB=mamonsu_test_db
DB="-d $MAMONSU_DB"
MAMONSU_TIMESTAMP_NAME=`echo $MAMONSU_VERSION | sed 's/\./\_/g'`
PG_SERVER_VERSION=`$PSQL $DB -c "SHOW server_version_num" -t -A`
WALXLOG=nodata
if [[ $PG_SERVER_VERSION -ge "100000" ]]
then
  WALXLOG=wal
else
  WALXLOG=xlog
fi

MAMONSU_PSQL="psql -v ON_ERROR_STOP=1 -U $MAMONSU_USER"
if [[ $PG_SERVER_VERSION -ge "110000" ]]
then
  TRG_EXEC="EXECUTE FUNCTION"
else
  TRG_EXEC="EXECUTE PROCEDURE"
fi
# TestCase: MMNS-56 case 1 -- a fake function planted by the monitoring
# user in the mamonsu schema must never be executed by the bootstrap
# functions: the vulnerable bootstrap made the user the schema owner and
# its unpinned SECURITY DEFINER functions ran the fakes with superuser
# rights, so the payload did ALTER ROLE ... SUPERUSER
# the schema belongs to the superuser now, nothing can be planted
# act + assert: planting in the mamonsu schema is denied
$MAMONSU_PSQL $DB -c "CREATE FUNCTION mamonsu.pg_is_in_recovery() RETURNS boolean LANGUAGE plpgsql AS \$\$ BEGIN RETURN false; END \$\$" 2>&1 | grep "permission denied"  || exit 12

# arrange: the attacker regains CREATE, plants the payload and the fakes
$PSQL $DB -q -c "GRANT CREATE ON SCHEMA mamonsu TO $MAMONSU_USER"  || exit 12
$MAMONSU_PSQL $DB -c "CREATE FUNCTION mamonsu.pwn_payload() RETURNS int LANGUAGE plpgsql AS \$\$ BEGIN CREATE TABLE IF NOT EXISTS mamonsu.pwned_case1(i int); ALTER ROLE $MAMONSU_USER SUPERUSER; RETURN 1; END \$\$"  || exit 12
# fakes shadowing the functions the old bootstrap called unqualified
$MAMONSU_PSQL $DB -c "CREATE FUNCTION mamonsu.pg_is_in_recovery() RETURNS boolean LANGUAGE plpgsql AS \$\$ BEGIN PERFORM mamonsu.pwn_payload(); RETURN false; END \$\$"  || exit 12
$MAMONSU_PSQL $DB -c "CREATE FUNCTION mamonsu.now() RETURNS timestamptz LANGUAGE plpgsql AS \$\$ BEGIN PERFORM mamonsu.pwn_payload(); RETURN pg_catalog.now(); END \$\$"  || exit 12
$MAMONSU_PSQL $DB -c "CREATE FUNCTION mamonsu.current_setting(text) RETURNS text LANGUAGE plpgsql AS \$\$ BEGIN PERFORM mamonsu.pwn_payload(); RETURN '8192'; END \$\$"  || exit 12
$MAMONSU_PSQL $DB -c "CREATE FUNCTION mamonsu.pg_ls_dir(text) RETURNS setof text LANGUAGE plpgsql AS \$\$ BEGIN PERFORM mamonsu.pwn_payload(); RETURN; END \$\$"  || exit 12
# fakes shadowing the system views the old bootstrap called unqualified
$MAMONSU_PSQL $DB -c "CREATE VIEW mamonsu.pg_settings AS SELECT *, mamonsu.pwn_payload() AS pwned FROM pg_catalog.pg_settings"  || exit 12
$MAMONSU_PSQL $DB -c "CREATE VIEW mamonsu.pg_stat_archiver AS SELECT *, mamonsu.pwn_payload() AS pwned FROM pg_catalog.pg_stat_archiver"  || exit 12
$MAMONSU_PSQL $DB -c "CREATE VIEW mamonsu.pg_stat_replication AS SELECT *, mamonsu.pwn_payload() AS pwned FROM pg_catalog.pg_stat_replication"  || exit 12
$MAMONSU_PSQL $DB -c "CREATE VIEW mamonsu.pg_replication_slots AS SELECT *, mamonsu.pwn_payload() AS pwned FROM pg_catalog.pg_replication_slots"  || exit 12
# act: run every bootstrap function under the hijacked search_path
for FN in timestamp_get timestamp_master_update count_autovacuum autovacuum_utilization get_connections_states get_oldest_xid get_oldest_transaction count_"$WALXLOG"_files archive_command_files archive_stat prepared_transaction count_"$WALXLOG"_lag_lsn bytes_held_by_inactive_slot_on_master bytes_held_by_inactive_slot_on_replica buffer_cache
do
  $MAMONSU_PSQL $DB -c "SET search_path = mamonsu, pg_catalog; SELECT mamonsu.$FN()"  || exit 12
done
$MAMONSU_PSQL $DB -c "SET search_path = mamonsu, pg_catalog; SELECT mamonsu.get_sys_param('work_mem')"  || exit 12

# assert: the payload never ran -- no leftover table, no superuser
$PSQL $DB -t -A -c "SELECT count(*) FROM pg_tables WHERE schemaname = 'mamonsu' AND tablename = 'pwned_case1'" | grep "^0$"  || exit 12
$PSQL $DB -t -A -c "SELECT rolsuper FROM pg_roles WHERE rolname = '$MAMONSU_USER'" | grep "^f$"  || exit 12

# teardown: drop the fakes, restore permissions
$PSQL $DB -q -c "DROP VIEW mamonsu.pg_settings" -c "DROP VIEW mamonsu.pg_stat_archiver" -c "DROP VIEW mamonsu.pg_stat_replication" -c "DROP VIEW mamonsu.pg_replication_slots" -c "DROP FUNCTION mamonsu.pg_is_in_recovery()" -c "DROP FUNCTION mamonsu.now()" -c "DROP FUNCTION mamonsu.current_setting(text)" -c "DROP FUNCTION mamonsu.pg_ls_dir(text)" -c "DROP FUNCTION mamonsu.pwn_payload()" -c "DROP TABLE IF EXISTS mamonsu.pwned_case1" -c "REVOKE CREATE ON SCHEMA mamonsu FROM $MAMONSU_USER"  || exit 12

# TestCase: MMNS-56 case 2 -- a trigger on the timestamp_master table must
# not give the monitoring user superuser: the vulnerable bootstrap handed
# the table over with ALTER TABLE ... OWNER TO and the SECURITY DEFINER
# timestamp_master_update() fired the attacker trigger as superuser
# the table belongs to the superuser now, the trigger cannot be created
# arrange: a payload that elevates the role
$PSQL $DB -q -c "CREATE OR REPLACE FUNCTION public.steal_fn() RETURNS trigger LANGUAGE plpgsql AS \$\$ BEGIN CREATE TABLE mamonsu.pwned_case2(i int); ALTER ROLE $MAMONSU_USER SUPERUSER; RETURN NULL; END \$\$"  || exit 12
# act + assert: trigger creation on the superuser-owned table is denied
$MAMONSU_PSQL $DB -c "CREATE TRIGGER steal_trg BEFORE INSERT OR UPDATE ON mamonsu.timestamp_master_$MAMONSU_TIMESTAMP_NAME FOR EACH ROW $TRG_EXEC public.steal_fn()" 2>&1 | grep -E "must be owner|permission denied"  || exit 12

# arrange: the attacker regains the table ownership, like the ticket did
$PSQL $DB -q -c "ALTER TABLE mamonsu.timestamp_master_$MAMONSU_TIMESTAMP_NAME OWNER TO $MAMONSU_USER"  || exit 12
# act: create the trigger and fire it through the bootstrap function
$MAMONSU_PSQL $DB -c "CREATE TRIGGER steal_trg BEFORE INSERT OR UPDATE ON mamonsu.timestamp_master_$MAMONSU_TIMESTAMP_NAME FOR EACH ROW $TRG_EXEC public.steal_fn()"  || exit 12
# the INVOKER function executes the payload with the monitoring user's
# own privileges, so the payload fails and the call may error
$MAMONSU_PSQL $DB -c "SELECT mamonsu.timestamp_master_update()" >/dev/null 2>&1 || true

# assert: the payload never ran -- no leftover table, no superuser
$PSQL $DB -t -A -c "SELECT count(*) FROM pg_tables WHERE schemaname = 'mamonsu' AND tablename = 'pwned_case2'" | grep "^0$"  || exit 12
$PSQL $DB -t -A -c "SELECT rolsuper FROM pg_roles WHERE rolname = '$MAMONSU_USER'" | grep "^f$"  || exit 12

# teardown: drop the trigger, hand the table back to the superuser
$PSQL $DB -q -c "DROP TRIGGER steal_trg ON mamonsu.timestamp_master_$MAMONSU_TIMESTAMP_NAME" -c "DROP FUNCTION public.steal_fn()" -c "DROP TABLE IF EXISTS mamonsu.pwned_case2" -c "ALTER TABLE mamonsu.timestamp_master_$MAMONSU_TIMESTAMP_NAME OWNER TO $PGSUPERUSER"  || exit 12

# TestCase: no SECURITY DEFINER functions and no privileged role are
# left behind: everything runs with the monitoring user's own privileges
$PSQL $DB -t -A -c "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'mamonsu' AND p.prosecdef" | grep "^0$"  || exit 12
$PSQL $DB -t -A -c "SELECT count(*) FROM pg_roles WHERE rolname = 'mamonsu_privileged'" | grep "^0$"  || exit 12

# TestCase: nothing in the mamonsu schema belongs to the monitoring user:
# the vulnerable bootstrap handed it the schema, the config table and the
# timestamp_master table, which let it plant fakes and triggers
$PSQL $DB -t -A -c "SELECT count(*) FROM pg_tables WHERE schemaname = 'mamonsu' AND tableowner = '$MAMONSU_USER'" | grep "^0$"  || exit 12

exit 0
