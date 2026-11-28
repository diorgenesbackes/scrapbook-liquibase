import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
VERSIONS = json.loads((ROOT / "config/versions.json").read_text())
TABLES = frozenset("""
accounts sessions oidc_requests account_operations events event_members invitations covers
opening_dispatches consent_notices records idempotent_operations upload_sessions files
storage_objects file_variants processing_jobs processing_attempts cleanup_jobs notifications
notification_attempts outbox_messages processed_messages audit_entries
""".split())
MIGRATOR = "scrapbook_migrator"
APP = "scrapbook_app"
BOOTSTRAP_ADMIN = "bootstrap_admin"


def run(args, *, cwd=ROOT, sql=None, env=None, timeout=120):
    return subprocess.run(
        args, cwd=cwd, input=sql, env=os.environ | (env or {}),
        text=True, capture_output=True, check=False, timeout=timeout,
    )


def checked(result, expected=None):
    output = result.stdout + result.stderr
    if expected is None and result.returncode:
        raise AssertionError(output)
    if expected is not None and (not result.returncode or expected not in output):
        raise AssertionError(f"Falha esperada contendo {expected!r}. Resultado: {output}")
    return result.stdout.strip()


class BaselineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory(prefix="scrapbook-baseline-")
        cls.addClassCleanup(temporary.cleanup)
        cls.baseline = Path(temporary.name)
        master = (ROOT / "db.changelog-master.yaml").read_text()
        includes = master.index("  - include:\n      file: changelogs/sprint-2/changelog.yaml")
        (cls.baseline / "db.changelog-master.yaml").write_text(master[:includes])
        (cls.baseline / "changelogs").symlink_to(ROOT / "changelogs", target_is_directory=True)
        cls.event_creation = cls.baseline / "event_creation"
        cls.event_creation.mkdir()
        photos = master.index("  - include:\n      file: changelogs/sprint-3/changelog.yaml")
        (cls.event_creation / "db.changelog-master.yaml").write_text(master[:photos])
        (cls.event_creation / "changelogs").symlink_to(ROOT / "changelogs", target_is_directory=True)
        cls.video_multipart = cls.baseline / "video_multipart"
        cls.video_multipart.mkdir()
        media = master.index("  - include:\n      file: changelogs/sprint-4/changelog.yaml")
        (cls.video_multipart / "db.changelog-master.yaml").write_text(master[:media])
        (cls.video_multipart / "changelogs").symlink_to(ROOT / "changelogs", target_is_directory=True)
        cls.media_preparation = cls.baseline / "media_preparation"
        prior_changelogs = cls.media_preparation / "changelogs"
        prior_media = prior_changelogs / "sprint-4"
        prior_media.mkdir(parents=True)
        (cls.media_preparation / "db.changelog-master.yaml").write_text(master)
        for sprint in ("sprint-1", "sprint-2", "sprint-3"):
            (prior_changelogs / sprint).symlink_to(ROOT / "changelogs" / sprint, target_is_directory=True)
        media_source = ROOT / "changelogs/sprint-4"
        for subdirectory in ("sql", "rollback"):
            (prior_media / subdirectory).symlink_to(media_source / subdirectory, target_is_directory=True)
        prior_changelog = (media_source / "changelog.yaml").read_text()
        recovery = prior_changelog.index("  - changeSet:\n      id: f10-story-004-media-recovery")
        (prior_media / "changelog.yaml").write_text(prior_changelog[:recovery])
        suffix = secrets.token_hex(8)
        cls.container = "scrapbook-f01-" + suffix
        cls.password = secrets.token_hex(24)
        image = VERSIONS["postgresImage"]
        checked(run(["docker", "run", "--rm", "-d", "--name", cls.container, "--publish",
                     "127.0.0.1::5432", "--env", "POSTGRES_PASSWORD", image],
                    env={"POSTGRES_PASSWORD": cls.password}))
        cls.addClassCleanup(checked_remove_container, cls.container)
        for _ in range(60):
            probe = run(["docker", "exec", cls.container, "pg_isready", "-h", "127.0.0.1"], timeout=5)
            if probe.returncode == 0:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("O PostgreSQL descartável não iniciou.")
        port = checked(run(["docker", "port", cls.container, "5432/tcp"]))
        if not port.startswith("127.0.0.1:") or not port.rsplit(":", 1)[1].isdigit():
            raise RuntimeError(f"Publicação Docker inesperada: {port}")
        cls.port = port.rsplit(":", 1)[1]
        cls.counter = 0
        checked(run(
            ["docker", "exec", "-i", cls.container, "psql", "-X", "-v", "ON_ERROR_STOP=1", "-U", "postgres"],
            sql=f"CREATE ROLE {BOOTSTRAP_ADMIN} LOGIN NOSUPERUSER CREATEROLE CREATEDB PASSWORD '{cls.password}'",
        ))
        cli_version = checked(run(["liquibase", "--version"]))
        if f'Liquibase Version: {VERSIONS["liquibase"]}' not in cli_version:
            raise RuntimeError(f'Usar Liquibase {VERSIONS["liquibase"]} no laboratório.')
        java = re.search(r"^Java Home (.+) \(Version ", cli_version, re.M)
        liquibase = re.search(r"^Liquibase Home: (.+)$", cli_version, re.M)
        if not java or not liquibase:
            raise RuntimeError("Não foi possível localizar o JDK e a instalação do Liquibase.")
        cls.runtime_env = {"JAVA_HOME": java.group(1), "LIQUIBASE_HOME": liquibase.group(1)}

    def setUp(self):
        type(self).counter += 1
        self.database = f"f01_case_{self.counter}"
        checked(self.psql(f"CREATE DATABASE {self.database} OWNER {BOOTSTRAP_ADMIN}", database="postgres"))
        bootstrap = (ROOT / "config/bootstrap.sql").read_text()
        checked(self.psql(bootstrap, user=BOOTSTRAP_ADMIN))
        checked(self.psql(
            f"ALTER ROLE {APP} PASSWORD '{self.password}'; "
            f"ALTER ROLE {MIGRATOR} PASSWORD '{self.password}'"
        ))
        checked(self.psql(bootstrap, user=BOOTSTRAP_ADMIN))

    def psql(self, sql, *, user="postgres", database=None):
        args = ["docker", "exec", "--interactive"]
        if user != "postgres":
            args += ["--env", "PGPASSWORD"]
        args.extend([self.container, "psql", "-qXAt", "--set=ON_ERROR_STOP=1",
                     "--dbname", database or self.database, "--username", user])
        if user != "postgres":
            args += ["--host", "127.0.0.1"]
        return run(args, sql=sql, env={"PGPASSWORD": self.password})

    def liquibase(self, command, *args, cwd=None):
        return run(
            [sys.executable, str(ROOT / "scripts/migrate.py"), command, *args], cwd=cwd or self.baseline,
            env=self.runtime_env | {"LIQUIBASE_COMMAND_PASSWORD": self.password,
                 "LIQUIBASE_COMMAND_URL": f"jdbc:postgresql://127.0.0.1:{self.port}/{self.database}"},
        )

    def installed_tables(self):
        return set(checked(self.psql("""
            SELECT tablename FROM pg_tables WHERE schemaname = 'scrapbook'
            AND tablename NOT IN ('databasechangelog', 'databasechangeloglock');
        """)).splitlines())

    def install(self):
        checked(self.liquibase("update"))

    def assert_history(self, count):
        self.assertEqual(str(count), checked(self.psql("SELECT count(*) FROM scrapbook.databasechangelog")))

    def test_install_single_schema_inventory(self):
        self.assertEqual("180006", checked(self.psql("SHOW server_version_num")))
        self.assertEqual("scrapbook_owner", checked(self.psql("SELECT current_user", user=MIGRATOR)))
        checked(self.liquibase("validate"))
        self.assertIn("CREATE TABLE scrapbook.accounts", checked(self.liquibase("update-sql")))
        self.assertEqual(set(), self.installed_tables())
        self.install()
        self.assertEqual(TABLES, self.installed_tables())
        self.assert_history(1)
        self.assertEqual("24", checked(self.psql("""
            SELECT count(*) FROM information_schema.columns
            WHERE table_schema = 'scrapbook' AND column_name = 'id'
            AND data_type = 'bigint' AND identity_generation = 'ALWAYS' AND is_nullable = 'NO';
        """)))
        self.assertEqual("24|34", checked(self.psql("""
            SELECT count(*) FILTER (WHERE contype = 'p'),
                count(*) FILTER (WHERE contype = 'f' AND confupdtype = 'r' AND confdeltype = 'r')
            FROM pg_constraint
            WHERE connamespace = 'scrapbook'::regnamespace
              AND conrelid NOT IN (
                  'scrapbook.databasechangelog'::regclass, 'scrapbook.databasechangeloglock'::regclass
              );
        """)))
        self.assertEqual("timestamp without time zone", checked(self.psql("""
            SELECT data_type FROM information_schema.columns WHERE table_schema = 'scrapbook'
            AND table_name = 'events' AND column_name = 'starts_at';
        """)))
        self.assertEqual("4", checked(self.psql("""
            SELECT count(*) FROM information_schema.columns WHERE table_schema = 'scrapbook'
            AND table_name = 'upload_sessions' AND column_name IN
                ('lease_token', 'lease_until', 'attempt_count', 'next_attempt_at');
        """)))
        self.assertEqual("t", checked(self.psql("""
            SELECT indisvalid AND indpred IS NOT NULL FROM pg_index
            WHERE indexrelid = 'scrapbook.ix_upload_sessions_worker_due'::regclass;
        """)))

    def test_reapply_preserves_catalog_and_detects_drift(self):
        self.install()
        first = checked(self.psql("SELECT scrapbook.foundation_signature()"))
        self.install()
        self.assertEqual(first, checked(self.psql("SELECT scrapbook.foundation_signature()")))
        self.assert_history(1)
        checked(self.psql("ALTER TABLE scrapbook.accounts ADD COLUMN unauthorized text"))
        checked(self.liquibase("update"), expected="divergência no catálogo")
        checked(self.liquibase("rollback-count", "--count=1"), expected="catálogo")
        self.assertEqual(TABLES, self.installed_tables())
        self.assert_history(1)

    def test_detect_incompatible_existing_object(self):
        checked(self.psql("CREATE TABLE scrapbook.accounts (unexpected text)", user=MIGRATOR))
        checked(self.liquibase("update"), expected="divergência no catálogo")
        self.assertEqual({"accounts"}, self.installed_tables())
        self.assertEqual("unexpected", checked(self.psql("""
            SELECT column_name FROM information_schema.columns WHERE table_schema = 'scrapbook'
            AND table_name = 'accounts';
        """)))

    def test_install_rejects_prior_liquibase_history(self):
        with tempfile.TemporaryDirectory(prefix="scrapbook-f01-prior-history-") as temp:
            filename = "fixture-prior.yaml"
            (Path(temp) / filename).write_text("""
databaseChangeLog:
  - changeSet:
      id: fixture-prior
      author: fixture
      changes:
        - sql:
            sql: SELECT 1;
""")
            checked(self.liquibase("update", f"--changelog-file={filename}", cwd=temp))
        history_query = "SELECT id, author, filename, orderexecuted, exectype FROM scrapbook.databasechangelog"
        original_history = checked(self.psql(history_query))
        self.assertEqual("fixture-prior|fixture|fixture-prior.yaml|1|EXECUTED", original_history)
        checked(self.liquibase("update"), expected="divergência no catálogo")
        self.assertEqual(set(), self.installed_tables())
        self.assertEqual(original_history, checked(self.psql(history_query)))

    def test_bootstrap_preserves_existing_administrator_membership_options(self):
        grant = "GRANT scrapbook_owner TO CURRENT_USER WITH INHERIT TRUE, SET FALSE GRANTED BY CURRENT_USER"
        revoke = "REVOKE scrapbook_owner FROM CURRENT_USER GRANTED BY CURRENT_USER"
        find_grant = """
            SELECT admin_option, inherit_option, set_option
            FROM pg_auth_members
            WHERE roleid = 'scrapbook_owner'::regrole
                AND member = 'bootstrap_admin'::regrole
                AND grantor = 'bootstrap_admin'::regrole
        """
        self.assertEqual("", checked(self.psql(find_grant)))
        checked(self.psql(grant, user=BOOTSTRAP_ADMIN))
        try:
            bootstrap = (ROOT / "config/bootstrap.sql").read_text()
            checked(self.psql(bootstrap, user=BOOTSTRAP_ADMIN))
            self.assertEqual("f|t|f", checked(self.psql(find_grant)))
            self.assertEqual(
                "f", checked(self.psql("SELECT pg_has_role(current_user, 'scrapbook_owner', 'SET')",
                                      user=BOOTSTRAP_ADMIN))
            )
        finally:
            checked(self.psql(revoke, user=BOOTSTRAP_ADMIN))

    def test_bootstrap_rejects_unexpected_role_membership(self):
        checked(self.psql("GRANT pg_read_all_data TO scrapbook_app WITH SET TRUE"))
        try:
            bootstrap = (ROOT / "config/bootstrap.sql").read_text()
            checked(self.psql(bootstrap), expected="Associação de roles incompatível")
            checked(self.liquibase("update"), expected="Associação de roles ou privilégios de runtime incompatíveis")
            self.assertEqual(set(), self.installed_tables())
        finally:
            checked(self.psql("REVOKE pg_read_all_data FROM scrapbook_app"))

    def test_bootstrap_rejects_global_and_schema_default_grants(self):
        bootstrap = (ROOT / "config/bootstrap.sql").read_text()
        for scope in ("", " IN SCHEMA scrapbook"):
            with self.subTest(scope=scope):
                alter = f"ALTER DEFAULT PRIVILEGES FOR ROLE scrapbook_owner{scope}"
                checked(self.psql(alter + " GRANT SELECT ON TABLES TO PUBLIC"))
                checked(self.psql(bootstrap), expected="Privilégios padrão incompatíveis")
                checked(self.psql(alter + " REVOKE SELECT ON TABLES FROM PUBLIC"))
        checked(self.psql(bootstrap))

    def test_install_rejects_unsafe_defaults_before_creating_controls(self):
        checked(self.psql("""
            ALTER DEFAULT PRIVILEGES FOR ROLE scrapbook_owner IN SCHEMA scrapbook
            GRANT SELECT, UPDATE ON TABLES TO scrapbook_app;
        """))
        checked(self.liquibase("update"), expected="Privilégios padrão incompatíveis")
        self.assertEqual(set(), self.installed_tables())
        self.assertEqual("0", checked(self.psql("""
            SELECT num_nonnulls(to_regclass('scrapbook.databasechangelog'),
                to_regclass('scrapbook.databasechangeloglock'));
        """)))

    def test_reapply_rejects_effective_read_on_liquibase_control(self):
        self.install()
        checked(self.psql("GRANT SELECT (id) ON scrapbook.databasechangelog TO scrapbook_app"))
        checked(self.liquibase("update"), expected="Privilégios efetivos incompatíveis nos controles do Liquibase")
        self.assertEqual(TABLES, self.installed_tables())
        self.assert_history(1)

    def test_reapply_rejects_control_grants_outside_matrix(self):
        role = "fixture_liquibase_reader"
        checked(self.psql(f"CREATE ROLE {role} NOLOGIN; GRANT USAGE ON SCHEMA scrapbook TO {role}"))
        history_query = """
            SELECT row_to_json(history)
            FROM scrapbook.databasechangelog AS history ORDER BY orderexecuted;
        """
        try:
            self.install()
            self.assert_history(1)
            original_history = checked(self.psql(history_query))
            for grant in (
                "SELECT ON scrapbook.databasechangelog",
                "UPDATE (locked) ON scrapbook.databasechangeloglock",
                "SELECT (ctid) ON scrapbook.databasechangelog",
                "SELECT (ctid) ON scrapbook.databasechangeloglock",
            ):
                with self.subTest(grant=grant):
                    checked(self.psql(f"GRANT {grant} TO {role}"))
                    try:
                        checked(self.liquibase("update"),
                                expected="Privilégios efetivos incompatíveis nos controles do Liquibase")
                    finally:
                        checked(self.psql(f"REVOKE {grant} FROM {role}"))
                    self.assertEqual(TABLES, self.installed_tables())
                    self.assertEqual(original_history, checked(self.psql(history_query)))
            self.install()
            self.assertEqual(original_history, checked(self.psql(history_query)))
        finally:
            checked(self.psql(f"DROP OWNED BY {role}; DROP ROLE {role}"))

    def test_application_permissions_and_audit(self):
        self.install()
        self.assertEqual("1", checked(self.psql(
            "INSERT INTO scrapbook.accounts(state) VALUES ('anonymized') RETURNING id", user=APP
        )))
        checked(self.psql("UPDATE scrapbook.accounts SET version = 1 WHERE id = 1", user=APP))
        checked(self.psql("""
            INSERT INTO scrapbook.audit_entries(area, actor_type, action, subject_type, outcome,
                correlation_id, expires_at)
            VALUES ('identity', 'system', 'fixture', 'account', 'success',
                '00000000-0000-0000-0000-000000000001', CURRENT_TIMESTAMP + INTERVAL '4320 hours');
        """, user=APP))
        for sql in (
            "CREATE TABLE scrapbook.forbidden (id bigint)",
            "ALTER TABLE scrapbook.accounts ADD COLUMN forbidden text",
            "DROP TABLE scrapbook.accounts",
            "SELECT * FROM scrapbook.databasechangelog",
            "SELECT * FROM scrapbook.databasechangeloglock",
            "SELECT * FROM scrapbook.audit_entries",
            "UPDATE scrapbook.audit_entries SET action = 'tampered'",
            "DELETE FROM scrapbook.audit_entries",
            "TRUNCATE TABLE scrapbook.audit_entries",
            "SELECT scrapbook.foundation_signature()",
        ):
            checked(self.psql(sql, user=APP), expected="permission denied" if "DROP" not in sql
                    and "ALTER" not in sql else "must be owner")
        checked(self.psql("SET ROLE scrapbook_owner", user=APP), expected="permission denied")
        self.assertEqual("t|f|f", checked(self.psql("""
            SELECT has_table_privilege('scrapbook_audit_reader', 'scrapbook.audit_entries', 'SELECT'),
                has_table_privilege('scrapbook_audit_reader', 'scrapbook.audit_entries', 'DELETE'),
                has_table_privilege('scrapbook_audit_reader', 'scrapbook.accounts', 'SELECT');
        """)))
        self.install()
        self.assert_history(1)

    def test_shared_technical_uniqueness(self):
        self.install()
        outbox = """
            INSERT INTO scrapbook.outbox_messages
                (message_id, type, protocol_version, payload, correlation_id, occurred_at, state, available_at)
            VALUES ('00000000-0000-0000-0000-000000000001', 'fixture', 1, '{}',
                '00000000-0000-0000-0000-000000000002', CURRENT_TIMESTAMP, 'pending', CURRENT_TIMESTAMP)
        """
        checked(self.psql(outbox, user=APP))
        checked(self.psql(outbox, user=APP), expected="uq_outbox_messages_message")
        inbox = """
            INSERT INTO scrapbook.processed_messages
                (consumer, source, message_id, payload_hash, state)
            VALUES ('fixture.a', 'internal', '00000000-0000-0000-0000-000000000001',
                decode(repeat('00', 32), 'hex'), 'processing')
        """
        checked(self.psql(inbox, user=APP))
        checked(self.psql(inbox, user=APP), expected="uq_processed_messages_internal")
        checked(self.psql(inbox.replace("fixture.a", "fixture.b"), user=APP))

    def test_failed_changeset_preserves_prior_history(self):
        self.install()
        with tempfile.TemporaryDirectory(prefix="scrapbook-f01-failing-") as temp:
            work = Path(temp)
            shutil.copytree(ROOT / "changelogs", work / "changelogs")
            original = (self.baseline / "db.changelog-master.yaml").read_text()
            (work / "db.changelog-master.yaml").write_text(original + """
  - changeSet:
      id: fixture-failure
      author: test
      changes:
        - sql:
            sql: CREATE TABLE scrapbook.fixture_uncommitted (id bigint)
        - sql:
            sql: SELECT id FROM scrapbook.fixture_missing
""")
            checked(self.liquibase("update", cwd=work), expected="fixture_missing")
        self.assertEqual(TABLES, self.installed_tables())
        self.assert_history(1)
        self.install()

    def prepare_evolution(self, work, *, incomplete=False):
        shutil.copytree(ROOT / "changelogs", work / "changelogs")
        original = (self.baseline / "db.changelog-master.yaml").read_text()
        evolution = """
  - changeSet:
      id: fixture-schema-generation
      author: scrapbook
      runInTransaction: true
      changes:
        - sql:
            sql: ALTER TABLE scrapbook.accounts ADD COLUMN fixture_first text, ADD COLUMN fixture_second text;
        - sql:
            sql: SELECT scrapbook.checkpoint_catalog('f01-story-001-base', 'fixture-schema-generation');
      rollback:
        - sql:
            splitStatements: false
            sql: |
              DO $verify$
              DECLARE
                  checkpoint jsonb := obj_description(
                      'scrapbook.foundation_signature()'::regprocedure::oid, 'pg_proc'
                  )::jsonb;
              BEGIN
                  IF checkpoint->>'generation' IS DISTINCT FROM 'fixture-schema-generation'
                      OR checkpoint->'signatures'->>'fixture-schema-generation'
                          IS DISTINCT FROM scrapbook.foundation_signature() THEN
                      RAISE EXCEPTION 'Catálogo incompatível com a reversão da fixture.';
                  END IF;
              END;
              $verify$;
              ALTER TABLE scrapbook.accounts DROP COLUMN fixture_first, DROP COLUMN fixture_second RESTRICT;
              SELECT scrapbook.checkpoint_catalog('fixture-schema-generation', 'f01-story-001-base', TRUE);
"""
        if incomplete:
            evolution = evolution.replace(", DROP COLUMN fixture_second", "")
        (work / "db.changelog-master.yaml").write_text(original + evolution)

    def test_schema_generation_can_be_reapplied_and_reverted(self):
        self.install()
        initial_signature = checked(self.psql("SELECT scrapbook.foundation_signature()"))
        with tempfile.TemporaryDirectory(prefix="scrapbook-f01-evolution-") as temp:
            work = Path(temp)
            self.prepare_evolution(work)
            for _ in range(2):
                checked(self.liquibase("update", cwd=work))
                self.assert_history(2)
                checked(self.liquibase("update", cwd=work))
                self.assert_history(2)
                checked(self.liquibase("rollback-count", "--count=1", cwd=work))
                self.assert_history(1)
                self.assertEqual(initial_signature, checked(self.psql("SELECT scrapbook.foundation_signature()")))
        self.install()
        self.assert_history(1)

    def test_incomplete_rollback_preserves_active_generation_and_history(self):
        self.install()
        with tempfile.TemporaryDirectory(prefix="scrapbook-f01-partial-rollback-") as temp:
            work = Path(temp)
            self.prepare_evolution(work, incomplete=True)
            checked(self.liquibase("update", cwd=work))
            checkpoint = "SELECT obj_description('scrapbook.foundation_signature()'::regprocedure::oid, 'pg_proc')"
            active = checked(self.psql(checkpoint))
            checked(self.liquibase("rollback-count", "--count=1", cwd=work),
                    expected="Catálogo incompatível com a assinatura registrada da geração f01-story-001-base")
            self.assertEqual(active, checked(self.psql(checkpoint)))
            self.assert_history(2)
            self.assertEqual("2", checked(self.psql("""
                SELECT count(*) FROM information_schema.columns
                WHERE table_schema = 'scrapbook' AND table_name = 'accounts'
                  AND column_name IN ('fixture_first', 'fixture_second');
            """)))
            checked(self.liquibase("update", cwd=work))
            self.assert_history(2)

    def test_sequence_definition_drift_blocks_update_and_rollback(self):
        self.install()
        checked(self.psql("ALTER SEQUENCE scrapbook.accounts_id_seq INCREMENT BY 10"))
        checked(self.liquibase("update"), expected="divergência no catálogo")
        checked(self.liquibase("rollback-count", "--count=1"), expected="catálogo")
        self.assertEqual(TABLES, self.installed_tables())
        self.assert_history(1)

    def test_audit_persistence_drift_blocks_update_and_rollback(self):
        self.install()
        signature_query = "SELECT scrapbook.foundation_signature()"
        original_signature = checked(self.psql(signature_query))
        checked(self.psql("ALTER TABLE scrapbook.audit_entries SET UNLOGGED"))
        self.assertNotEqual(original_signature, checked(self.psql(signature_query)))
        checked(self.liquibase("update"), expected="divergência no catálogo")
        checked(self.liquibase("rollback-count", "--count=1"), expected="catálogo")
        self.assertEqual(TABLES, self.installed_tables())
        self.assert_history(1)
        checked(self.psql("ALTER TABLE scrapbook.audit_entries SET LOGGED"))
        self.assertEqual(original_signature, checked(self.psql(signature_query)))
        self.install()
        self.assert_history(1)

    def test_rollback_and_reapply_empty_baseline(self):
        self.install()
        checked(self.liquibase("rollback-count", "--count=1"))
        self.assertEqual(set(), self.installed_tables())
        self.assert_history(0)
        self.assertEqual("f", checked(self.psql("""
            SELECT to_regprocedure('scrapbook.foundation_signature()') IS NOT NULL;
        """)))
        self.install()
        self.assertEqual(TABLES, self.installed_tables())

    def test_fargate_preflight_verifies_applied_generation(self):
        checked(self.liquibase("update", cwd=ROOT))
        runtime = self.runtime_env
        driver = Path(runtime["LIQUIBASE_HOME"]) / "internal/lib/postgresql.jar"
        environment = runtime | {
            "LIQUIBASE_COMMAND_PASSWORD": self.password,
            "LIQUIBASE_COMMAND_URL": f"jdbc:postgresql://127.0.0.1:{self.port}/{self.database}",
        }
        command = [
            str(Path(runtime["JAVA_HOME"]) / "bin/java"), "--class-path", str(driver),
            "scripts/MigrationPreflight.java", "config/preflight.sql",
        ]
        generation = (ROOT / "config/catalog-generation.txt").read_text().strip()
        checked(run([*command, generation], env=environment))
        checked(run([*command, "geracao-divergente"], env=environment), expected="geração ativa difere")

    def test_event_creation_extension_preserves_existing_events_and_rolls_back(self):
        self.install()
        signature = checked(self.psql("SELECT scrapbook.foundation_signature()"))
        self.add_fixture_event()
        for _ in range(2):
            checked(self.liquibase("update", cwd=self.event_creation))
            checked(self.liquibase("update", cwd=self.event_creation))
            self.assert_history(2)
            self.assertEqual("t", checked(self.psql(
                "SELECT creation_key_hash IS NULL AND creation_payload_hash IS NULL FROM scrapbook.events")))
            checked(self.liquibase("rollback-count", "--count=1", cwd=self.event_creation))
            self.assert_history(1)
            self.assertEqual(signature, checked(self.psql("SELECT scrapbook.foundation_signature()")))
            self.assertEqual("Evento sintético", checked(self.psql("SELECT name FROM scrapbook.events")))

    def test_event_creation_extension_refuses_incomplete_hashes_and_populated_rollback(self):
        checked(self.liquibase("update", cwd=self.event_creation))
        self.add_fixture_event()
        checked(self.psql("UPDATE scrapbook.events SET creation_key_hash = decode(repeat('ab', 32), 'hex')", user=APP),
                expected="ck_events_creation_hashes")
        checked(self.psql("""
            UPDATE scrapbook.events
            SET creation_key_hash = decode(repeat('ab', 32), 'hex'),
                creation_payload_hash = decode(repeat('cd', 32), 'hex')
        """, user=APP))
        checked(self.liquibase("rollback-count", "--count=1", cwd=self.event_creation), expected="descartaria chaves")
        self.assert_history(2)
        self.assertEqual("32|32", checked(self.psql(
            "SELECT octet_length(creation_key_hash), octet_length(creation_payload_hash) FROM scrapbook.events")))

    def test_photo_receipts_upgrade_and_empty_rollback_preserve_prior_rows(self):
        checked(self.liquibase("update", cwd=self.event_creation))
        prior_signature = checked(self.psql("SELECT scrapbook.foundation_signature()"))
        self.add_photo_fixture()
        for _ in range(2):
            self.install_photo_receipts()
            self.assert_history(3)
            self.assertEqual("2|0", checked(self.psql("""
                SELECT count(*), count(receipt_event_at) FROM scrapbook.storage_objects
            """, user=APP)))
            self.assertEqual("0", checked(self.psql("SELECT count(*) FROM scrapbook.photo_upload_receipts", user=APP)))
            checked(self.liquibase("rollback-count", "--count=1", cwd=self.video_multipart))
            self.assert_history(2)
            self.assertEqual(prior_signature, checked(self.psql("SELECT scrapbook.foundation_signature()")))
            self.assertEqual("2", checked(self.psql("SELECT count(*) FROM scrapbook.storage_objects", user=APP)))

    def test_photo_receipts_require_version_and_protect_populated_rollback(self):
        self.install_photo_receipts()
        self.add_photo_fixture()
        proof = "receipt_event_at = '2032-03-01T16:00:00.123456Z', receipt_event_kind = 'put'"
        update = "UPDATE scrapbook.storage_objects SET "
        checked(self.psql(update + "receipt_event_kind = 'put'", user=APP),
                expected="ck_storage_objects_receipt_event")
        checked(self.psql(update + proof, user=APP), expected="ck_storage_objects_receipt_event")
        checked(self.psql(update + proof + ", version_id = 'null', observed_at = CURRENT_TIMESTAMP", user=APP),
                expected="ck_storage_objects_receipt_event")
        set_proof = update + proof + ", version_id = 'fixture-version', observed_at = CURRENT_TIMESTAMP"
        checked(self.psql(set_proof + " WHERE kind = 'original'", user=APP), expected="ck_storage_objects_receipt_event")
        checked(self.psql(set_proof + " WHERE kind = 'temporary'", user=APP))
        self.assertEqual("t", checked(self.psql("""
            SELECT receipt_event_at = '2032-03-01T16:00:00.123456Z' AND receipt_event_kind = 'put'
            FROM scrapbook.storage_objects WHERE kind = 'temporary'
        """, user=APP)))
        checked(self.liquibase("rollback-count", "--count=1", cwd=self.video_multipart), expected="descartaria evidências")
        self.assert_history(3)

    def test_photo_receipt_history_grants_exact_version_cleanup(self):
        self.install_photo_receipts()
        self.add_photo_fixture()
        insert = """
            INSERT INTO scrapbook.photo_upload_receipts (storage_object_id, version_id, received_at, size, cleanup_after)
            SELECT id, '{version}', '2032-03-01T16:00:00Z', 13, '2032-03-02T16:00:00Z'
            FROM scrapbook.storage_objects WHERE kind = 'temporary'
            RETURNING id, event_kind;
        """
        self.assertEqual("1|put", checked(self.psql(insert.format(version="fixture-v1"), user=APP)))
        checked(self.psql(insert.format(version="fixture-v1"), user=APP), expected="uq_photo_upload_receipts_version")
        checked(self.psql(insert.format(version="fixture-v2"), user=APP))
        checked(self.psql("""
            UPDATE scrapbook.photo_upload_receipts SET deleted_at = CURRENT_TIMESTAMP WHERE version_id = 'fixture-v1'
        """, user=APP))
        self.assertEqual("2|1", checked(self.psql("""
            SELECT count(*), count(deleted_at) FROM scrapbook.photo_upload_receipts
        """, user=APP)))
        for forbidden in ("UPDATE scrapbook.photo_upload_receipts SET size = 5",
                          "DELETE FROM scrapbook.photo_upload_receipts",
                          "ALTER TABLE scrapbook.photo_upload_receipts ADD COLUMN fixture text"):
            checked(self.psql(forbidden, user=APP), expected="photo_upload_receipts")
        self.assertEqual("f", checked(self.psql("""
            SELECT has_sequence_privilege('scrapbook_app', 'scrapbook.photo_upload_receipts_id_seq', 'USAGE')
        """)))
        checked(self.liquibase("rollback-count", "--count=1", cwd=self.video_multipart), expected="descartaria evidências")
        self.assert_history(3)

    def test_photo_receipt_schema_drift_blocks_rollback(self):
        self.install_photo_receipts()
        checked(self.psql("ALTER TABLE scrapbook.photo_upload_receipts ADD COLUMN fixture_unexpected text"))
        checked(self.liquibase("rollback-count", "--count=1", cwd=self.video_multipart), expected="divergência no catálogo")
        self.assert_history(3)
        self.assertIn("photo_upload_receipts", self.installed_tables())

    def install_photo_receipts(self):
        checked(self.liquibase("update", cwd=self.video_multipart))
        checked(self.liquibase("rollback-count", "--count=1", cwd=self.video_multipart))

    def test_video_multipart_empty_rollback_keeps_photo_receipt(self):
        self.install_photo_receipts()
        signature = checked(self.psql("SELECT scrapbook.foundation_signature()"))
        self.add_photo_fixture()
        checked(self.add_media_receipt("put"))
        for _ in range(2):
            checked(self.liquibase("update", cwd=self.video_multipart))
            checked(self.liquibase("update", cwd=self.video_multipart))
            self.assert_history(4)
            self.assertEqual("1", checked(self.psql(
                "SELECT count(*) FROM scrapbook.files WHERE multipart_checksums IS NULL", user=APP,
            )))
            checked(self.liquibase("rollback-count", "--count=1", cwd=self.video_multipart))
            self.assert_history(3)
            self.assertEqual(signature, checked(self.psql("SELECT scrapbook.foundation_signature()")))
            self.assertEqual("put", checked(self.psql(
                "SELECT event_kind FROM scrapbook.photo_upload_receipts", user=APP,
            )))

    def test_video_multipart_checksums_require_a_supported_manifest_shape(self):
        checked(self.liquibase("update", cwd=self.video_multipart))
        self.add_photo_fixture()
        digest = "decode(repeat('ab', 32), 'hex')"
        set_checksums = "UPDATE scrapbook.files SET multipart_checksums = "
        checked(self.psql(set_checksums + f"ARRAY[{digest}, {digest}]", user=APP),
                expected="ck_files_multipart_checksums")
        checked(self.psql("UPDATE scrapbook.files SET kind = 'video', declared_size = 33554432", user=APP))
        for malformed in ("ARRAY[]::bytea[]", f"ARRAY[{digest}]", f"ARRAY[{digest}, NULL::bytea]",
                          f"ARRAY[[{digest}, {digest}]]", f"array_fill({digest}, ARRAY[31])"):
            checked(self.psql(set_checksums + malformed, user=APP), expected="ck_files_multipart_checksums")
        checked(self.psql(set_checksums + f"ARRAY[{digest}, {digest}]", user=APP))
        self.assertEqual("2", checked(self.psql(
            "SELECT cardinality(multipart_checksums) FROM scrapbook.files", user=APP,
        )))
        checked(self.liquibase("rollback-count", "--count=1", cwd=self.video_multipart), expected="descartaria dados")
        self.assert_history(4)

    def test_video_multipart_receipt_is_preserved_on_blocked_rollback(self):
        checked(self.liquibase("update", cwd=self.video_multipart))
        self.add_photo_fixture()
        checked(self.add_media_receipt("unsupported"), expected="ck_photo_upload_receipts_kind")
        checked(self.add_media_receipt("complete_multipart"))
        checked(self.liquibase("rollback-count", "--count=1", cwd=self.video_multipart), expected="descartaria dados")
        self.assert_history(4)
        self.assertEqual("complete_multipart", checked(self.psql(
            "SELECT event_kind FROM scrapbook.photo_upload_receipts", user=APP,
        )))

    def add_processing_job_fixture(self):
        checked(self.psql("""
            INSERT INTO scrapbook.processing_jobs (
                processing_jobs_files_id, kind, profile_version, profile, state, next_attempt_at
            )
            SELECT id, 'photo_prepare', 1, '{}', 'pending', CURRENT_TIMESTAMP
            FROM scrapbook.files
        """, user=APP))

    def test_media_preparation_upgrade_reapply_and_rollback_preserve_f08_data(self):
        checked(self.liquibase("update", cwd=self.video_multipart))
        prior_signature = checked(self.psql("SELECT scrapbook.foundation_signature()"))
        self.add_photo_fixture()
        checked(self.add_media_receipt("put"))
        self.add_processing_job_fixture()
        for _ in range(2):
            checked(self.liquibase("update", cwd=self.media_preparation))
            checked(self.liquibase("update", cwd=self.media_preparation))
            self.assert_history(5)
            self.assertEqual("0|1", checked(self.psql("""
                SELECT num_nonnulls(confirmation_message_id, confirmation_correlation_id, confirmed_at), retry_cycle
                FROM scrapbook.processing_jobs
            """, user=APP)))
            checked(self.liquibase("rollback-count", "--count=1", cwd=self.media_preparation))
            self.assert_history(4)
            self.assertEqual(prior_signature, checked(self.psql("SELECT scrapbook.foundation_signature()")))
            self.assertEqual("1", checked(self.psql("SELECT count(*) FROM scrapbook.processing_jobs", user=APP)))
            self.assertEqual("1", checked(self.psql("SELECT count(*) FROM scrapbook.photo_upload_receipts", user=APP)))

    def test_media_preparation_protects_confirmation_and_provider_submit_evidence(self):
        checked(self.liquibase("update", cwd=self.media_preparation))
        self.add_photo_fixture()
        self.add_processing_job_fixture()
        checked(self.psql("""
            UPDATE scrapbook.processing_jobs SET confirmed_at = CURRENT_TIMESTAMP
        """, user=APP), expected="ck_processing_jobs_confirmation")
        checked(self.psql("""
            UPDATE scrapbook.processing_jobs SET retry_cycle = 0
        """, user=APP), expected="ck_processing_jobs_confirmation")
        insert_attempt = """
            INSERT INTO scrapbook.processing_attempts (
                processing_attempts_processing_jobs_id, processing_attempts_files_id,
                number, request_key, provider, output_prefix, state, started_at, provider_submit_started_at
            )
            SELECT id, processing_jobs_files_id, 1, gen_random_uuid(), '{provider}',
                'submissions/derived/fixture/', 'created',
                '2032-03-01T16:00:00Z', '{submitted}'
            FROM scrapbook.processing_jobs
        """
        for provider, submitted in (("local", "2032-03-01T16:00:01Z"), ("mediaconvert", "2032-03-01T15:59:59Z")):
            checked(self.psql(insert_attempt.format(provider=provider, submitted=submitted), user=APP),
                    expected="ck_processing_attempts_provider_submit_started_at")
        checked(self.psql(insert_attempt.format(provider="mediaconvert", submitted="2032-03-01T16:00:01Z"), user=APP))
        checked(self.liquibase("rollback-count", "--count=1", cwd=self.media_preparation),
                expected="descartaria evidências")
        checked(self.psql("UPDATE scrapbook.processing_attempts SET provider_submit_started_at = NULL", user=APP))
        checked(self.psql("""
            UPDATE scrapbook.processing_jobs SET confirmation_message_id = gen_random_uuid(),
                confirmation_correlation_id = gen_random_uuid(), confirmed_at = '2032-03-01T16:00:00.123456Z'
        """, user=APP))
        checked(self.liquibase("rollback-count", "--count=1", cwd=self.media_preparation),
                expected="descartaria evidências")
        self.assertEqual("t", checked(self.psql("""
            SELECT confirmed_at = '2032-03-01T16:00:00.123456Z' AND confirmation_message_id IS NOT NULL
            FROM scrapbook.processing_jobs
        """, user=APP)))
        checked(self.psql("ALTER TABLE scrapbook.processing_jobs DROP COLUMN confirmed_at", user=APP),
                expected="must be owner of table processing_jobs")
        self.assert_history(5)

    def test_media_recovery_upgrade_reapply_and_rollback_preserve_prior_jobs(self):
        checked(self.liquibase("update", cwd=self.media_preparation))
        prior_signature = checked(self.psql("SELECT scrapbook.foundation_signature()"))
        self.add_photo_fixture()
        self.add_processing_job_fixture()
        for _ in range(2):
            checked(self.liquibase("update", cwd=ROOT))
            checked(self.liquibase("update", cwd=ROOT))
            self.assert_history(6)
            self.assertEqual("1|f", checked(self.psql("""
                SELECT id, is_historical FROM scrapbook.processing_jobs
            """, user=APP)))
            self.assertEqual("t", checked(self.psql("""
                SELECT indisvalid AND indpred IS NOT NULL
                    AND pg_get_indexdef(indexrelid) LIKE '%(kind, is_historical, next_attempt_at, id)%'
                FROM pg_index
                WHERE indexrelid = 'scrapbook.ix_processing_jobs_historical_eligible'::regclass
            """)))
            checked(self.liquibase("rollback-count", "--count=1", cwd=ROOT))
            self.assert_history(5)
            self.assertEqual(prior_signature, checked(self.psql("SELECT scrapbook.foundation_signature()")))
            self.assertEqual("1", checked(self.psql("SELECT id FROM scrapbook.processing_jobs", user=APP)))
            self.assertEqual("f", checked(self.psql("""
                SELECT has_schema_privilege('scrapbook_media_operator', 'scrapbook', 'USAGE')
            """)))

    def test_media_recovery_rollback_preserves_completed_historical_jobs(self):
        checked(self.liquibase("update", cwd=ROOT))
        self.add_photo_fixture()
        self.add_processing_job_fixture()
        checked(self.psql("""
            UPDATE scrapbook.processing_jobs
            SET is_historical = TRUE, state = 'completed', completed_at = CURRENT_TIMESTAMP
        """, user=APP))
        checked(self.liquibase("rollback-count", "--count=1", cwd=ROOT),
                expected="descartaria evidências ou configuração")
        self.assertEqual("t|completed", checked(self.psql("""
            SELECT is_historical, state FROM scrapbook.processing_jobs
        """, user=APP)))
        self.assert_history(6)

    def test_media_recovery_rollback_preserves_audited_operations(self):
        checked(self.liquibase("update", cwd=ROOT))
        checked(self.psql("""
            INSERT INTO scrapbook.audit_entries(area, actor_type, action, subject_type, outcome,
                correlation_id, expires_at)
            VALUES ('records', 'system', 'media.reopen', 'file', 'success',
                gen_random_uuid(), CURRENT_TIMESTAMP + INTERVAL '4320 hours')
        """, user=APP))
        checked(self.liquibase("rollback-count", "--count=1", cwd=ROOT),
                expected="descartaria evidências ou configuração")
        self.assertEqual("1", checked(self.psql("SELECT count(*) FROM scrapbook.audit_entries")))
        self.assert_history(6)

    def test_media_recovery_operator_has_explicit_and_limited_access(self):
        operator = "scrapbook_media_operator"
        runner = "fixture_media_runner"
        bootstrap = (ROOT / "config/bootstrap.sql").read_text()
        checked(self.liquibase("update", cwd=ROOT))
        self.assertEqual("f|f|f", checked(self.psql(f"""
            SELECT pg_has_role('{APP}', '{operator}', 'MEMBER'),
                pg_has_role('{MIGRATOR}', '{operator}', 'MEMBER'),
                pg_has_role('scrapbook_owner', '{operator}', 'MEMBER')
        """)))
        self.assertEqual("t", checked(self.psql(f"""
            SELECT NOT (rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb OR rolcreaterole
                OR rolreplication OR rolbypassrls)
            FROM pg_roles WHERE rolname = '{operator}'
        """)))
        self.add_photo_fixture()
        checked(self.psql(f"CREATE ROLE {runner} LOGIN NOINHERIT PASSWORD '{self.password}'"))
        self.addCleanup(lambda: checked(self.psql(f"DROP ROLE {runner}")))
        checked(self.psql("SELECT id FROM scrapbook.files", user=runner), expected="permission denied")
        checked(self.psql(f"GRANT {operator} TO {runner} WITH INHERIT TRUE, SET FALSE"))
        checked(self.psql(bootstrap, user=BOOTSTRAP_ADMIN))
        self.assertEqual(f"{runner}|t|f", checked(self.psql(f"""
            SELECT session_user, pg_has_role(session_user, '{operator}', 'MEMBER'),
                pg_has_role(session_user, '{operator}', 'SET')
        """, user=runner)))
        self.assertEqual("1", checked(self.psql("SELECT id FROM scrapbook.files FOR UPDATE", user=runner)))
        checked(self.psql("""
            INSERT INTO scrapbook.processing_jobs (
                processing_jobs_files_id, kind, profile_version, profile, state, next_attempt_at, is_historical
            )
            SELECT id, 'photo_prepare', 1, '{}', 'pending', CURRENT_TIMESTAMP, TRUE
            FROM scrapbook.files;
            UPDATE scrapbook.files SET processing_state = 'pending', version = version + 1;
            INSERT INTO scrapbook.audit_entries(area, actor_type, action, subject_type, outcome,
                correlation_id, expires_at)
            VALUES ('records', 'system', 'fixture', 'file', 'success',
                gen_random_uuid(), CURRENT_TIMESTAMP + INTERVAL '4320 hours');
        """, user=runner))
        self.assertEqual("t", checked(self.psql("SELECT is_historical FROM scrapbook.processing_jobs", user=runner)))
        self.assertEqual("1", checked(self.psql("SELECT count(*) FROM scrapbook.audit_entries WHERE action = 'fixture'")))
        for sql in (
            "SELECT id FROM scrapbook.records FOR UPDATE",
            "SELECT sender_name, caption, message FROM scrapbook.records",
            "SELECT authorization_hash FROM scrapbook.idempotent_operations",
            "UPDATE scrapbook.records SET state = 'confirmed'",
            "UPDATE scrapbook.files SET validation_state = 'valid'",
            "UPDATE scrapbook.storage_objects SET version_id = 'other-version'",
            "UPDATE scrapbook.storage_objects SET object_key = 'other-object'",
            "UPDATE scrapbook.outbox_messages SET published_at = CURRENT_TIMESTAMP",
            "UPDATE scrapbook.processing_jobs SET is_historical = FALSE",
            "UPDATE scrapbook.processed_messages SET version = 12",
            "SELECT * FROM scrapbook.audit_entries",
            "UPDATE scrapbook.audit_entries SET action = 'tampered'",
            "DELETE FROM scrapbook.audit_entries",
            "TRUNCATE TABLE scrapbook.audit_entries",
            "SELECT * FROM scrapbook.databasechangelog",
            "CREATE TABLE scrapbook.forbidden (id bigint)",
            "SET ROLE scrapbook_owner",
        ):
            with self.subTest(sql=sql):
                checked(self.psql(sql, user=runner), expected="permission denied")

    def test_media_recovery_rejects_operator_membership_for_the_application(self):
        checked(self.psql(f"GRANT scrapbook_media_operator TO {APP} WITH INHERIT TRUE"))
        try:
            checked(self.psql((ROOT / "config/bootstrap.sql").read_text()), expected="Associação de roles incompatível")
            checked(self.liquibase("update", cwd=ROOT), expected="Associação de roles ou privilégios de runtime")
        finally:
            checked(self.psql(f"REVOKE scrapbook_media_operator FROM {APP}"))

    def add_media_receipt(self, event_kind):
        return self.psql(f"""
            INSERT INTO scrapbook.photo_upload_receipts (
                storage_object_id, version_id, received_at, event_kind, size, cleanup_after
            )
            SELECT id, 'fixture-v1', '2032-03-01T16:00:00Z', '{event_kind}', 13, '2032-03-02T16:00:00Z'
            FROM scrapbook.storage_objects WHERE kind = 'temporary'
        """, user=APP)

    def add_photo_fixture(self):
        self.add_fixture_event()
        checked(self.psql("""
            WITH notice AS (
                INSERT INTO scrapbook.consent_notices (code, body, body_hash, effective_at)
                VALUES ('fixture', 'Aviso sintético', decode(repeat('ab', 32), 'hex'), CURRENT_TIMESTAMP)
                RETURNING id
            ), record AS (
                INSERT INTO scrapbook.records (
                    records_events_id, records_consent_notices_id, category, format, sender_name,
                    expected_file_count, consented_at, submitted_at, state
                )
                SELECT events.id, notice.id, 'testimonial', 'photo', 'Visitante sintético',
                    1, '2032-03-01 11:55:00', '2032-03-01 11:55:00', 'receiving'
                FROM scrapbook.events CROSS JOIN notice
                RETURNING id
            ), file AS (
                INSERT INTO scrapbook.files (
                    files_records_id, position, client_key, kind, declared_type, declared_size,
                    validation_state, processing_state
                )
                SELECT id, 1, gen_random_uuid(), 'photo', 'image/jpeg', 13, 'expected', 'not_requested'
                FROM record
                RETURNING id
            )
            INSERT INTO scrapbook.storage_objects (storage_objects_files_id, kind, state, bucket, object_key)
            SELECT file.id, objects.kind, 'planned', 'scrapbook-fixture', objects.key
            FROM file CROSS JOIN (VALUES ('temporary', 'temporary/fixture'), ('original', 'original/fixture'))
                AS objects (kind, key)
        """, user=APP))

    def add_fixture_event(self):
        checked(self.psql("""
            WITH account AS (INSERT INTO scrapbook.accounts (state) VALUES ('anonymized') RETURNING id)
            INSERT INTO scrapbook.events (
                events_creator_accounts_id, code, name, starts_at, submission_opens_at, submission_closes_at,
                completion_deadline_at, opening_mode, opens_at, access_state
            )
            SELECT id, repeat('a', 43), 'Evento sintético', '2032-02-29 19:00', '2032-02-29 17:00',
                '2032-03-01 12:00', '2032-03-01 13:00', 'scheduled', '2033-02-28 00:00', 'flexible'
            FROM account
        """, user=APP))

    def test_rollback_refuses_populated_baseline_and_external_dependencies(self):
        self.install()
        checked(self.psql("INSERT INTO scrapbook.accounts(state) VALUES ('anonymized')", user=APP))
        checked(self.liquibase("rollback-count", "--count=1"), expected="contém dados")
        self.assertEqual(TABLES, self.installed_tables())
        self.assert_history(1)
        checked(self.psql("DELETE FROM scrapbook.accounts"))
        checked(self.psql("CREATE VIEW public.fixture_dependency AS SELECT id FROM scrapbook.accounts"))
        checked(self.liquibase("rollback-count", "--count=1"), expected="depends")
        self.assertEqual(TABLES, self.installed_tables())
        self.assert_history(1)


def checked_remove_container(container):
    checked(run(["docker", "rm", "-f", container]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
