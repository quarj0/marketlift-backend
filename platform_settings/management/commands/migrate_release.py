"""Serialize release migrations before a web process starts serving traffic."""

import time

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

# Fixed application-specific PostgreSQL session lock, shared by web replicas.
MIGRATION_LOCK_ID = 0x4D4C4D4947524154


class Command(BaseCommand):
    help = "Apply database migrations under a PostgreSQL release lock."

    def add_arguments(self, parser):
        parser.add_argument("--lock-timeout", type=float, default=60)

    def handle(self, *args, **options):
        if connection.vendor != "postgresql":
            raise CommandError("Release migration locking requires PostgreSQL.")
        if options["lock_timeout"] < 0:
            raise CommandError("Lock timeout must not be negative.")
        deadline = time.monotonic() + options["lock_timeout"]
        while True:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_lock(%s)", [MIGRATION_LOCK_ID])
                acquired = cursor.fetchone()[0]
            if acquired:
                break
            if time.monotonic() >= deadline:
                raise CommandError(
                    "Another release is migrating the database. Retry startup shortly."
                )
            time.sleep(1)
        try:
            call_command(
                "migrate", interactive=False, stdout=self.stdout, stderr=self.stderr
            )
            call_command(
                "install_posting_catalog", stdout=self.stdout, stderr=self.stderr
            )
        finally:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [MIGRATION_LOCK_ID])
