"""Test migrations, work filters and note visibility using isolated SQLite."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import nonebot
from sqlalchemy import select

nonebot.init(log_level='ERROR')
from plugins.TickTracker import database as db
from plugins.TickTracker.models import BusinessDayState, Commission, DailyNote, Game, User
from plugins.TickTracker.timeutil import ensure_business_day, init_reset_hour
from plugins.TickTracker.webui.auth import create_admin_token, create_user_token
from plugins.TickTracker.webui.server import create_app


class CommissionPreferencesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / 'sample.sqlite')
        self.addAsyncCleanup(db.close_db)
        await db.init_db(self.path)
        await init_reset_hour(4)
        async with db.get_session() as session:
            admin = await session.scalar(select(User).where(User.role == 'admin'))
            a, b, g = User(name='customer-a'), User(name='customer-b'), Game(name='shared game')
            session.add_all((a, b, g))
            await session.flush()
            self.user_a, self.user_b, self.game = a.id, b.id, g.id
            ca = Commission(user_id=a.id, game_id=g.id, completed_count=3)
            cb = Commission(user_id=b.id, game_id=g.id, completed_count=5)
            session.add_all((ca, cb))
            await session.flush()
            self.ca, self.cb = ca.id, cb.id
            secret = 'isolated-test-only'
            self.admin = self.bearer(create_admin_token(admin.id, admin.name, secret))
            self.a = self.bearer(create_user_token(a.id, a.name, secret))
            self.b = self.bearer(create_user_token(b.id, b.name, secret))
        app = create_app(secret)
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test')
        self.addAsyncCleanup(self.http.aclose)

    @staticmethod
    def bearer(token):
        return {'Authorization': f'Bearer {token}'}

    async def change(self, path, data):
        res = await self.http.patch(f'/api/admin/{path}', headers=self.admin, json=data)
        self.assertEqual(res.status_code, 200, res.text)

    async def test_preferences_are_incremental_and_pause_excludes_only_batch_default(self):
        await self.change(f'commissions/{self.ca}', {'pinned': True, 'persistent_note': 'play settings'})
        await self.change(f'commissions/{self.ca}', {'paused': True})
        res = await self.http.get('/api/admin/commissions', headers=self.admin)
        ca = next(r for r in res.json() if r['id'] == self.ca)
        self.assertEqual((ca['pinned'], ca['paused'], ca['completed_count'], ca['persistent_note']), (True, True, 3, 'play settings'))
        batch = {'items': [{'user_id': self.user_a, 'game_id': self.game}, {'user_id': self.user_b, 'game_id': self.game}]}
        r = await self.http.post('/api/admin/checkin/batch', headers=self.admin, json=batch)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([item['status'] for item in r.json()['results']], ['paused', 'checked'])
        self.assertEqual((r.json()['paused'], r.json()['checked']), (1, 1))
        r = await self.http.post('/api/admin/checkin/batch', headers=self.admin, json={
            'items': batch['items'][:1], 'skip_paused': False,
        })
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['checked'], 1)
        r = await self.http.post('/api/user/me/checkin', headers=self.a, json={'game_id': self.game})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['completed_count'], 5)
        r = await self.http.post('/api/admin/checkin', headers=self.admin, json={'user_id': self.user_a, 'game_id': self.game})
        self.assertEqual(r.status_code, 200, r.text)
        await self.change(f'commissions/{self.ca}', {'paused': False})
        async with db.get_session() as session:
            ca = await session.get(Commission, self.ca)
            self.assertEqual((ca.paused, ca.pinned, ca.completed_count), (False, True, 6))

    async def test_notes_belong_to_one_customer_and_survive_rollover(self):
        await self.change(f'users/{self.user_a}', {'persistent_note': '  Account note  '})
        await self.change(f'commissions/{self.ca}', {'persistent_note': 'Game note'})
        async with db.get_session() as session:
            state = await session.get(BusinessDayState, 1)
            session.add(DailyNote(user_id=self.user_a, note_date=state.active_day, content='Today only'))
            await session.flush()
            after = datetime.fromisoformat(state.active_day).replace(hour=state.effective_hour) + timedelta(days=1)
            await ensure_business_day(session, after, for_write=True)
        for token, note, game_note in ((self.a, 'Account note', 'Game note'), (self.b, None, None)):
            r = await self.http.get('/api/user/me/note', headers=token)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json(), {'content': '', 'account_note': note})
            r = await self.http.get('/api/user/me/commissions', headers=token)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()[0]['persistent_note'], game_note)
            self.assertNotIn('pinned', r.json()[0])
        r = await self.http.patch(f'/api/admin/users/{self.user_a}', headers=self.b, json={'persistent_note': 'no'})
        self.assertEqual(r.status_code, 403)
        await self.change(f'users/{self.user_a}', {'persistent_note': ''})
        await self.change(f'commissions/{self.ca}', {'persistent_note': ''})
        self.assertIsNone((await self.http.get('/api/user/me/note', headers=self.a)).json()['account_note'])
        self.assertIsNone((await self.http.get('/api/user/me/commissions', headers=self.a)).json()[0]['persistent_note'])

    async def test_legacy_schema_adds_columns_without_touching_counts(self):
        await db.close_db()
        with closing(sqlite3.connect(self.path)) as legacy:
            for table, columns in [('users', ('persistent_note',)), ('commissions', ('persistent_note', 'paused', 'pinned'))]:
                for name in columns:
                    legacy.execute(f'ALTER TABLE {table} DROP COLUMN {name}')
            legacy.commit()
        for _ in range(2):
            await db.init_db(self.path)
            async with db.get_session() as session:
                row = await session.get(Commission, self.ca)
                customer = await session.get(User, self.user_a)
                self.assertEqual((row.completed_count, row.pinned, row.paused), (3, False, False))
                self.assertIsNone(row.persistent_note)
                self.assertIsNone(customer.persistent_note)
            await db.close_db()
