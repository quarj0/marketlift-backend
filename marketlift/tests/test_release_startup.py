import os
import subprocess
import tempfile
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase

from accounts.auth_services import create_email_verification
from accounts.models import User

from platform_settings.management.commands.migrate_release import MIGRATION_LOCK_ID


class StartupContractTests(SimpleTestCase):
    def run_startup(self, migration_exit):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "python").write_text(
                f'#!/bin/sh\nprintf "migrate:%s\\n" "$*" >> "$STARTUP_TEST_LOG"\nexit {migration_exit}\n'
            )
            (path / "daphne").write_text(
                '#!/bin/sh\nprintf "serve:%s\\n" "$*" >> "$STARTUP_TEST_LOG"\n'
            )
            for executable in (path / "python", path / "daphne"):
                executable.chmod(0o700)
            logfile = path / "events"
            result = subprocess.run(
                ["sh", str(settings.BASE_DIR / "scripts/start_web.sh")],
                env={
                    **os.environ,
                    "PATH": f"{directory}:{os.environ['PATH']}",
                    "PORT": "9876",
                    "STARTUP_TEST_LOG": str(logfile),
                },
                capture_output=True,
                timeout=10,
            )
            return result.returncode, logfile.read_text().splitlines()

    def test_migrations_finish_before_web_starts_and_configured_port_is_used(self):
        status, events = self.run_startup(0)
        self.assertEqual(status, 0)
        self.assertEqual(
            events,
            [
                "migrate:manage.py migrate_release",
                "serve:-b 0.0.0.0 -p 9876 marketlift.asgi:application",
            ],
        )

    def test_docker_healthcheck_uses_the_same_configured_port_as_the_web_server(self):
        import socket
        import sys

        lines = (settings.BASE_DIR / "Dockerfile.server").read_text().splitlines()
        command = next(
            line.strip() for line in lines if line.strip().startswith('CMD python -c "')
        )
        code = command.removeprefix('CMD python -c "').removesuffix('"')
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            result = subprocess.run(
                [sys.executable, "-c", code],
                env={**os.environ, "PORT": str(listener.getsockname()[1])},
                capture_output=True,
                timeout=10,
            )
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_migration_failure_prevents_web_from_serving(self):
        status, events = self.run_startup(42)
        self.assertEqual(status, 42)
        self.assertEqual(events, ["migrate:manage.py migrate_release"])


class MigrationLockTests(TransactionTestCase):
    def try_lock(self, other):
        with other.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [MIGRATION_LOCK_ID])
            return cursor.fetchone()[0]

    def test_replicas_cannot_migrate_concurrently(self):
        other = connection.copy()
        try:

            def migrate(*args, **kwargs):
                self.assertFalse(self.try_lock(other))

            with patch(
                "platform_settings.management.commands.migrate_release.call_command",
                side_effect=migrate,
            ) as apply:
                call_command("migrate_release", stdout=StringIO())
                self.assertEqual(
                    [call.args[0] for call in apply.call_args_list],
                    ["migrate", "install_posting_catalog"],
                )
            self.assertTrue(self.try_lock(other))
        finally:
            other.close()

    def test_failed_migration_releases_the_lock_for_retry(self):
        other = connection.copy()
        try:
            with patch(
                "platform_settings.management.commands.migrate_release.call_command",
                side_effect=RuntimeError("migration failed"),
            ):
                with self.assertRaises(RuntimeError):
                    call_command("migrate_release", stdout=StringIO())
            self.assertTrue(self.try_lock(other))
        finally:
            other.close()

    def test_busy_release_lock_does_not_start_another_migration(self):
        other = connection.copy()
        try:
            self.assertTrue(self.try_lock(other))
            with patch(
                "platform_settings.management.commands.migrate_release.call_command"
            ) as apply:
                with self.assertRaises(CommandError):
                    call_command("migrate_release", lock_timeout=0, stdout=StringIO())
                apply.assert_not_called()
        finally:
            other.close()


class VerificationUpgradeTests(TransactionTestCase):
    def test_release_repairs_the_old_schema_before_email_verification(self):
        # Only the disposable Django test database is downgraded here. Simulate
        # the deployed schema in the supplied UndefinedColumn traceback.
        targets = MigrationExecutor(connection).loader.graph.leaf_nodes()
        try:
            MigrationExecutor(connection).migrate(
                [("sellers", "0006_seller_store_details")]
            )
            response = self.client.get("/api/v1/ready/")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["checks"]["migrations"], "pending")
            call_command("migrate_release", stdout=StringIO())
            self.assertFalse(MigrationExecutor(connection).migration_plan(targets))

            user = User.objects.create_user(
                email="release-upgrade@example.com",
                full_name="Upgrade Tester",
                is_active=False,
            )
            _, code = create_email_verification(user=user, send=False)
            response = self.client.post(
                "/api/v1/auth/verify-email/",
                {"userId": str(user.pk), "code": code},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()["success"])
            self.assertTrue(response.json()["user"]["emailVerified"])
        finally:
            MigrationExecutor(connection).migrate(targets)
