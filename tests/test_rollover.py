"""Focused business-day rollover tests using only isolated SQLite databases."""
from datetime import datetime
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import nonebot
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

try:
    nonebot.get_driver()
except ValueError:
    nonebot.init(log_level="ERROR")

from plugins.TickTracker.models import (
    Base,
    BusinessDayState,
    Commission,
    DailyNote,
    Game,
    SystemSettings,
    User,
)
from plugins.TickTracker.timeutil import (
    ensure_business_day,
    init_reset_hour,
    save_reset_hour,
    SHANGHAI,
    set_reset_hour,
    shanghai_now_naive,
)


class BusinessDayRolloverTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "rollover.db"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{self.db_path}")
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.temp_dir.cleanup()

    async def seed(self, *, hour: int = 4, active_day: str = "2026-02-01"):
        async with self.sessions() as session:
            # Core INSERT intentionally bypasses database.py's process-wide
            # User.before_insert sequence hook. The isolated test database has no
            # user_id_sequence table and does not need to exercise ID allocation.
            await session.execute(
                User.__table__.insert().values(id=1, name="test-user")
            )
            session.add_all(
                [
                    Game(id=1, name="test-game"),
                    BusinessDayState(
                        id=1,
                        active_day=active_day,
                        effective_hour=hour,
                        desired_hour=hour,
                    ),
                ]
            )
            session.add(Commission(user_id=1, game_id=1, completed_count=7, checked_in=True))
            session.add(DailyNote(user_id=1, note_date=active_day, content="today"))
            await session.commit()

    async def test_boundary_cleanup_and_preserve_completed_counts(self):
        await self.seed()
        async with self.sessions() as session:
            before = await ensure_business_day(session, datetime(2026, 2, 2, 3, 59))
            self.assertEqual(before, "2026-02-01")
        async with self.sessions() as session:
            at_boundary = await ensure_business_day(session, datetime(2026, 2, 2, 4, 0))
            self.assertEqual(at_boundary, "2026-02-02")
            await session.commit()
        async with self.sessions() as session:
            commission = (await session.execute(select(Commission))).scalar_one()
            state = (await session.execute(select(BusinessDayState))).scalar_one()
            notes = (await session.execute(select(DailyNote))).scalars().all()
            self.assertFalse(commission.checked_in)
            self.assertEqual(commission.completed_count, 7)
            self.assertEqual(state.active_day, "2026-02-02")
            self.assertEqual(notes, [])

    async def test_hour_change_waits_for_current_day_end(self):
        await self.seed()
        async with self.sessions() as session:
            effective = await save_reset_hour(session, 1, datetime(2026, 2, 1, 12, 0))
            self.assertEqual(effective, 4)
            await session.commit()

        async with self.sessions() as session:
            current = await ensure_business_day(session, datetime(2026, 2, 2, 0, 59))
            self.assertEqual(current, "2026-02-01")
            await session.commit()

        async with self.sessions() as session:
            transitioned = await ensure_business_day(session, datetime(2026, 2, 2, 4, 0))
            self.assertEqual(transitioned, "2026-02-02")
            state = (await session.execute(select(BusinessDayState))).scalar_one()
            self.assertEqual(state.effective_hour, 1)
            self.assertEqual(state.desired_hour, 1)
            await session.commit()

        async with self.sessions() as session:
            self.assertEqual(
                await ensure_business_day(session, datetime(2026, 2, 3, 0, 59)),
                "2026-02-02",
            )
            self.assertEqual(
                await ensure_business_day(session, datetime(2026, 2, 3, 1, 0)),
                "2026-02-03",
            )

    async def test_later_new_hour_transition_does_not_revert_to_natural_date(self):
        await self.seed()
        async with self.sessions() as session:
            self.assertEqual(
                await save_reset_hour(session, 6, datetime(2026, 2, 1, 12, 0)), 4
            )
            await session.commit()
        # Original boundary (04:00) ends Feb 1. New effective boundary is 06:00.
        async with self.sessions() as session:
            self.assertEqual(
                await ensure_business_day(session, datetime(2026, 2, 2, 4, 0)),
                "2026-02-02",
            )
            state = (await session.execute(select(BusinessDayState))).scalar_one()
            self.assertEqual(state.effective_hour, 6)
            await session.commit()
        # On the transition day at 05:00 the new natural formula would classify
        # this as Feb 1. Persisted active_day must already be Feb 2 and never roll back.
        async with self.sessions() as session:
            self.assertEqual(
                await ensure_business_day(session, datetime(2026, 2, 2, 5, 0)),
                "2026-02-02",
            )
        # On Feb 3 at 05:00, the new-hour natural formula says Feb 2. The persisted
        # state must continue to say Feb 2 until its 06:00 end, never move backwards.
        async with self.sessions() as session:
            self.assertEqual(
                await ensure_business_day(session, datetime(2026, 2, 3, 5, 0)),
                "2026-02-02",
            )

    async def test_late_rollover_restart_and_repeat_within_minute(self):
        await self.seed()
        async with self.sessions() as session:
            first = await ensure_business_day(session, datetime(2026, 2, 5, 12, 30))
            self.assertEqual(first, "2026-02-05")
            await session.commit()

        async with self.sessions() as session:
            again = await ensure_business_day(session, datetime(2026, 2, 5, 12, 30, 30))
            self.assertEqual(again, "2026-02-05")
            commission = (await session.execute(select(Commission))).scalar_one()
            self.assertFalse(commission.checked_in)
            self.assertEqual(commission.completed_count, 7)

    async def test_shanghai_clock_and_naive_wall_time(self):
        now = shanghai_now_naive()
        self.assertIsNone(now.tzinfo)
        set_reset_hour(4)
        await self.seed()
        async with self.sessions() as session:
            self.assertEqual(
                await ensure_business_day(session, datetime(2026, 2, 2, 3, 59)),
                "2026-02-01",
            )

    async def test_legacy_first_state_only_clears_expired_or_undated_checks(self):
        """Create the pre-upgrade shape: commissions but no BusinessDayState."""
        async with self.sessions() as session:
            await session.execute(
                User.__table__.insert().values(id=1, name="test-user")
            )
            session.add_all(
                [
                    Game(id=1, name="test-game"),
                    Game(id=2, name="old-game"),
                    Game(id=3, name="undated-game"),
                    SystemSettings(id=1, reset_hour=4),
                    Commission(
                        user_id=1,
                        game_id=1,
                        completed_count=11,
                        checked_in=True,
                        last_checked_in_at=datetime(2026, 2, 2, 5, 0),
                    ),
                    Commission(
                        user_id=1,
                        game_id=2,
                        completed_count=4,
                        checked_in=True,
                        last_checked_in_at=datetime(2026, 2, 1, 3, 59),
                    ),
                    Commission(
                        user_id=1,
                        game_id=3,
                        completed_count=2,
                        checked_in=True,
                        last_checked_in_at=None,
                    ),
                    DailyNote(user_id=1, note_date="2026-02-02", content="keep today"),
                ]
            )
            await session.commit()

        # Exercise actual startup initialization with an isolated async DB session
        # factory and fixed Shanghai moment; this is the legacy DB upgrade path.
        from plugins.TickTracker import database

        previous_factory = database._async_session_factory
        database._async_session_factory = self.sessions
        try:
            with patch(
                "plugins.TickTracker.timeutil._as_shanghai",
                return_value=datetime(2026, 2, 2, 5, 0, tzinfo=SHANGHAI),
            ):
                self.assertEqual(await init_reset_hour(4), 4)
        finally:
            database._async_session_factory = previous_factory

        async with self.sessions() as session:
            rows = (await session.execute(select(Commission).order_by(Commission.id))).scalars().all()
            state = (await session.execute(select(BusinessDayState))).scalar_one()
            notes = (await session.execute(select(DailyNote))).scalars().all()
            self.assertTrue(rows[0].checked_in)  # same-business-day check survives
            self.assertEqual(rows[0].completed_count, 11)
            self.assertFalse(rows[1].checked_in)  # stale timestamp is cleared
            self.assertEqual(rows[1].completed_count, 4)
            self.assertFalse(rows[2].checked_in)  # an undated legacy check is cleared
            self.assertEqual(rows[2].completed_count, 2)
            self.assertEqual(state.active_day, "2026-02-02")
            self.assertEqual([n.content for n in notes], ["keep today"])

    async def test_explicit_shanghai_timezone_for_datetime_inputs(self):
        await self.seed()
        # 20:00 UTC is the next day at 04:00 Shanghai. Aware input converts to Shanghai.
        from datetime import timezone

        async with self.sessions() as session:
            day = await ensure_business_day(
                session, datetime(2026, 2, 1, 20, 0, tzinfo=timezone.utc)
            )
            self.assertEqual(day, "2026-02-02")
