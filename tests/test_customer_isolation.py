"""Regression tests for SQLite user-owned data isolation.

Run from the repository root with:
    .venv/Scripts/python.exe -m unittest discover -s plugins/TickTracker/tests -p test_customer_isolation.py
"""
import importlib
import sqlite3
import sys
import tempfile
import types
import unittest
from contextlib import closing
from pathlib import Path


# Import database.py without running the NoneBot plugin entrypoint (__init__.py).
PLUGIN_DIR = Path(__file__).resolve().parents[1]
PACKAGE_NAME = "plugins.TickTracker"
if PACKAGE_NAME not in sys.modules:
    package = types.ModuleType(PACKAGE_NAME)
    package.__path__ = [str(PLUGIN_DIR)]
    sys.modules[PACKAGE_NAME] = package

database = importlib.import_module(f"{PACKAGE_NAME}.database")
models = importlib.import_module(f"{PACKAGE_NAME}.models")


class CustomerIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="ticktracker-isolation-")
        self.db_path = str(Path(self.temp_dir.name) / "test.sqlite3")
        await database.init_db(self.db_path)

    async def asyncTearDown(self):
        await database.close_db()
        self.temp_dir.cleanup()

    async def test_user_delete_cascades_and_reused_id_starts_without_old_data(self):
        from sqlalchemy import delete, func, select

        factory = database.get_session_factory()
        async with factory() as session:
            user = models.User(name="customer-to-delete")
            game = models.Game(name="isolation-test-game")
            session.add_all([user, game])
            await session.flush()
            old_user_id = user.id
            session.add(
                models.Commission(
                    user_id=user.id,
                    game_id=game.id,
                    completed_count=7,
                )
            )
            session.add_all(
                [
                    models.DailyNote(
                        user_id=user.id,
                        note_date="2026-11-29",
                        content="old customer's note",
                    ),
                    models.ReminderSetting(
                        user_id=user.id,
                        enabled=True,
                        push_time="21:30",
                    ),
                    models.OidcBinding(
                        provider_id="test-provider",
                        sub="old-customer-subject",
                        user_id=user.id,
                        is_admin=False,
                    ),
                    models.PasskeyCredential(
                        user_id=user.id,
                        is_admin=False,
                        credential_id="old-customer-credential",
                        public_key="test-public-key",
                    ),
                ]
            )
            await session.commit()

            # Ensure FK enforcement is enabled on the actual pooled aiosqlite
            # connection, not just on a startup/migration connection.
            connection = await session.connection()
            enabled = await connection.exec_driver_sql("PRAGMA foreign_keys")
            self.assertEqual(enabled.scalar_one(), 1)

            # A bulk SQL delete bypasses ORM relationship cascades, so the
            # dependent row disappearing specifically verifies ON DELETE CASCADE.
            await session.execute(
                delete(models.User).where(models.User.id == user.id)
            )
            await session.commit()
            for owned_model in (
                models.Commission,
                models.DailyNote,
                models.ReminderSetting,
                models.OidcBinding,
                models.PasskeyCredential,
            ):
                with self.subTest(table=owned_model.__tablename__):
                    remaining = await session.scalar(
                        select(func.count()).select_from(owned_model)
                    )
                    self.assertEqual(remaining, 0)

            with self.assertRaisesRegex(RuntimeError, "already reserved"):
                session.add(
                    models.User(id=old_user_id, name="old-id-reuse-attempt")
                )
                await session.flush()
            await session.rollback()

        # The reservation is durable across process/database-engine restarts.
        await database.close_db()
        await database.init_db(self.db_path)
        factory = database.get_session_factory()
        async with factory() as session:
            replacement = models.User(name="replacement-customer")
            session.add(replacement)
            await session.flush()
            # The persistent sequence reserves IDs even after a user row is
            # deleted, preventing a future account from reusing old JWT `sub`s.
            self.assertGreater(replacement.id, old_user_id)
            for owned_model in (
                models.Commission,
                models.DailyNote,
                models.ReminderSetting,
                models.OidcBinding,
                models.PasskeyCredential,
            ):
                with self.subTest(table=owned_model.__tablename__):
                    self.assertEqual(
                        await session.scalar(
                            select(func.count())
                            .select_from(owned_model)
                            .where(owned_model.user_id == replacement.id)
                        ),
                        0,
                    )

    async def test_legacy_orphan_fails_closed_without_deleting_history(self):
        from sqlalchemy import func, select

        factory = database.get_session_factory()
        async with factory() as session:
            game = models.Game(name="orphan-test-game")
            session.add(game)
            await session.commit()
            game_id = game.id

        await database.close_db()

        # Simulate rows left by a legacy connection/database where SQLite FK
        # enforcement was not enabled. The separate connection is to the
        # temporary test database only.
        with closing(sqlite3.connect(self.db_path)) as legacy_connection:
            legacy_connection.execute("PRAGMA foreign_keys=OFF")
            legacy_connection.execute(
                "INSERT INTO commissions "
                "(user_id, game_id, completed_count, checked_in) "
                "VALUES (?, ?, ?, ?)",
                (2, game_id, 11, 0),
            )
            legacy_connection.commit()

        with self.assertRaisesRegex(RuntimeError, "orphaned user references"):
            await database.init_db(self.db_path)

        # Failed startup leaves the existing historical row untouched, and it
        # does not leave a partially initialized session factory exposed.
        self.assertIsNone(database.get_engine())
        self.assertIsNone(database.get_session_factory())
        with closing(sqlite3.connect(self.db_path)) as legacy_connection:
            orphan = legacy_connection.execute(
                "SELECT user_id, completed_count FROM commissions"
            ).fetchone()
        self.assertEqual(orphan, (2, 11))

        # Explicit operator reconciliation: archive the row, then remove it from
        # the live table. Startup may now proceed; the orphan ID remains reserved.
        with closing(sqlite3.connect(self.db_path)) as legacy_connection:
            legacy_connection.execute(
                "CREATE TABLE archived_orphan_commissions "
                "(user_id INTEGER, game_id INTEGER, completed_count INTEGER, checked_in INTEGER)"
            )
            legacy_connection.execute(
                "INSERT INTO archived_orphan_commissions "
                "SELECT user_id, game_id, completed_count, checked_in FROM commissions"
            )
            legacy_connection.execute("DELETE FROM commissions")
            legacy_connection.commit()

        await database.init_db(self.db_path)
        factory = database.get_session_factory()
        async with factory() as session:
            replacement = models.User(name="customer-after-reconciliation")
            session.add(replacement)
            await session.flush()
            self.assertGreater(replacement.id, 2)
            self.assertEqual(
                await session.scalar(
                    select(func.count()).select_from(models.Commission)
                ),
                0,
            )

        with closing(sqlite3.connect(self.db_path)) as legacy_connection:
            archived = legacy_connection.execute(
                "SELECT user_id, completed_count FROM archived_orphan_commissions"
            ).fetchone()
        self.assertEqual(archived, (2, 11))


if __name__ == "__main__":
    unittest.main()
