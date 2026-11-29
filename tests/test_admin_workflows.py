"""Integration checks against a fresh SQLite file; no running bot or credentials needed."""
import asyncio
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import nonebot
from pydantic import ValidationError
from sqlalchemy import select
from starlette.requests import Request

nonebot.init(log_level="ERROR")
from plugins.TickTracker import database as db
from plugins.TickTracker import scheduler
from plugins.TickTracker.models import AuditLog, BusinessDayState, Commission, Game, ReminderSetting, SystemSettings, User
from plugins.TickTracker.timeutil import init_reset_hour
from plugins.TickTracker.webui.routes import admin, user


class AdminWorkflows(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        await db.init_db(str(Path(tmp.name) / 'test.sqlite'))
        self.addAsyncCleanup(db.close_db)
        await init_reset_hour(4)
        self.request = Request({'type': 'http', 'headers': [], 'client': ('127.0.0.1', 1)})

    async def test_two_tabs_one_registration(self):
        async with db.get_session() as session:
            u, g = User(name='sample'), Game(name='sample')
            session.add_all([u, g]); await session.flush()
            uid, gid = u.id, g.id
            session.add(Commission(user_id=uid, game_id=gid))
        body = admin.BatchCheckinRequest(items=[{'user_id': uid, 'game_id': gid}])
        results = await asyncio.gather(*(admin.admin_checkin_batch(body, self.request, {}) for _ in range(8)))
        self.assertEqual(sum(r['checked'] for r in results), 1)
        self.assertEqual(sum(r['skipped'] for r in results), 7)
        # Explicit extra work is still additive, not silently skipped.
        extra = admin.CheckinRequest(user_id=uid, game_id=gid, count=2)
        await asyncio.gather(*(admin.admin_checkin(extra, self.request, {}) for _ in range(3)))
        async with db.get_session() as session:
            self.assertEqual(await session.scalar(select(Commission.completed_count)), 7)

    async def test_secret_write_only_and_legacy_log_hidden(self):
        marker = 'test-value, with=delimiters'
        opts = admin.UpdateSettingsRequest(smtp_password=marker)
        self.assertIsNone((await admin.update_settings(opts, self.request, {}))['smtp_password'])
        self.assertIsNone((await admin.get_settings({}))['smtp_password'])
        await admin.update_settings(admin.UpdateSettingsRequest(reset_hour=7), self.request, {})
        async with db.get_session() as session:
            self.assertEqual(await session.scalar(select(SystemSettings.smtp_password)), marker)
            self.assertFalse(any(marker in (d or '') for d in await session.scalars(select(AuditLog.detail))))
            session.add(AuditLog(actor_type='admin', actor_name='admin', action='修改系统设置', detail=f'smtp_password={marker}'))
        self.assertNotIn(marker, str(await admin.list_audit_logs(_={})))
        self.assertFalse(await admin.list_audit_logs(q=marker, _={}))

    def test_invalid_counts_and_hours(self):
        for v in [0, -1, True, 1.5]:
            with self.assertRaises(ValidationError):
                admin.CheckinRequest(user_id=1, game_id=1, count=v)
            with self.assertRaises(ValidationError):
                user.UserCheckinRequest(game_id=1, count=v)
        for v in [-1, 24, False]:
            with self.assertRaises(ValidationError):
                admin.UpdateSettingsRequest(reset_hour=v)

    async def test_reminder_at_reset_reads_rollover_before_sending(self):
        boundary = datetime(2026, 11, 29, 4)
        async with db.get_session() as session:
            state = await session.get(BusinessDayState, 1)
            state.active_day, state.effective_hour, state.desired_hour = '2026-11-28', 4, 4
            customer, game = User(name='sample', qq_id=10001), Game(name='sample')
            session.add_all([customer, game]); await session.flush()
            session.add_all([Commission(user_id=customer.id, game_id=game.id, checked_in=True, completed_count=5),
                             ReminderSetting(user_id=customer.id, enabled=True, push_time='04:00')])
        bot = AsyncMock()
        from plugins.TickTracker import timeutil
        with patch.object(scheduler, 'shanghai_now_naive', return_value=boundary), \
                patch.object(timeutil, '_as_shanghai', return_value=boundary.replace(tzinfo=timeutil.SHANGHAI)), \
                patch('nonebot.get_bot', return_value=bot):
            # Run in the unfavorable order: sender first, then daily reset, then a duplicate tick.
            await scheduler._send_reminders()
            await scheduler._reset_checkin_status()
            await scheduler._send_reminders()
        bot.send_private_msg.assert_awaited_once()
        self.assertIn('未完成', bot.send_private_msg.await_args.kwargs['message'])
        async with db.get_session() as session:
            self.assertEqual(await session.scalar(select(ReminderSetting.last_sent_date)), '2026-11-29')
            self.assertEqual(await session.scalar(select(Commission.completed_count)), 5)
