import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

source, project, mode = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
sys.path[:0] = [str(source.resolve()), str(project.resolve())]
sys.argv = [sys.argv[0], "-v"]

import broadcast as bc
import broadcast_ui as bu
import config
from database import Database

if mode == "baseline":
    assert not hasattr(bu.BroadcastUI, "waiting_schedule")
    assert not hasattr(bu, "cb_library_open")
    with tempfile.TemporaryDirectory() as tmp:
        async def original():
            db = Database(Path(tmp) / "baseline.db")
            await db.connect()
            try:
                try:
                    await bc.create_broadcast_record(bc.BroadcastDraft(text="Test"), 1, db=db)
                except sqlite3.OperationalError as exc:
                    assert "media_json" in str(exc), exc
                    print("BASELINE_OK: no schedule or interactive history; missing media_json reproduced")
                else:
                    raise AssertionError("Expected missing media_json on the original fresh schema")
            finally:
                await db.close()
        asyncio.run(original())
    raise SystemExit(0)


class BroadcastTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "test.db"
        self.db = Database(self.path)
        await self.db.connect()
        self.addAsyncCleanup(self.db.close)
        self.draft = bc.BroadcastDraft(
            author_id=42, text="Промо", entities_json='[{"type":"bold","offset":0,"length":5}]',
            media=[bc.BroadcastMedia("file-123")],
            buttons=[bc.BroadcastButton("Купить", "https://example.com", "success", "123")],
            buttons_per_row=2,
        )

    def assert_same_content(self, draft):
        for field in ("text", "entities_json", "media", "buttons", "buttons_per_row"):
            self.assertEqual(getattr(draft, field), getattr(self.draft, field))

    async def test_history_and_multiple_templates_round_trip(self):
        bid = await bc.create_broadcast_record(self.draft, 3, db=self.db)
        self.assert_same_content(bc.draft_from_record(await bc.get_broadcast(bid, db=self.db)))
        for number in range(5):
            tid = await bc.save_template(f"Промо {number}", self.draft, db=self.db)
            self.assert_same_content((await bc.get_template(tid, db=self.db))[1])
        self.assertEqual([r["name"] for r in await bc.list_templates(2, 1, db=self.db)],
                         ["Промо 3", "Промо 2"])

    async def test_version_one_database_preserves_old_photo(self):
        await self.db.execute("DROP INDEX idx_broadcasts_due")
        await self.db.execute("ALTER TABLE broadcasts DROP COLUMN scheduled_at")
        await self.db.execute("ALTER TABLE broadcasts DROP COLUMN media_json")
        await self.db.set_meta("schema_version", "1")
        await self.db.execute(
            "INSERT INTO broadcasts(photo_file_id, created_at, status) VALUES ('old-photo', 1, 'completed')"
        )
        await self.db.close()
        await self.db.connect()
        row = (await bc.get_broadcast_history(db=self.db))[0]
        self.assertEqual(bc.draft_from_record(row).photo_file_id, "old-photo")
        self.assertEqual(await self.db.get_meta("schema_version"), "2")
        await bc.create_broadcast_record(self.draft, 1, db=self.db)

    async def test_schedule_persists_through_restart_and_only_sends_due(self):
        now = config.utc_timestamp()
        run = await bc.create_broadcast_record(self.draft, 0, scheduled_at=now + 60, db=self.db)
        future = await bc.create_broadcast_record(self.draft, 0, scheduled_at=now + 120, db=self.db)
        self.draft.text = "Изменённый черновик"
        await self.db.close()
        await self.db.connect()
        self.assertEqual(await bc.recover_stuck_broadcasts(db=self.db), 0)
        bot = SimpleNamespace(send_photo=AsyncMock())
        with patch.object(bc.analytics, "get_active_user_ids", new=AsyncMock(return_value=[101])) as recipients:
            self.assertFalse(await bc.run_due_broadcast(bot, db=self.db))
            recipients.assert_not_awaited()
            with patch.object(config, "utc_timestamp", return_value=now + 61):
                self.assertEqual(await asyncio.gather(
                    bc.run_due_broadcast(bot, db=self.db), bc.run_due_broadcast(bot, db=self.db)
                ), [True, False])
        bot.send_photo.assert_awaited_once()
        self.assertEqual(bot.send_photo.await_args.kwargs["caption"], "Промо")
        self.assertEqual(bot.send_photo.await_args.kwargs["photo"], "file-123")
        self.assertEqual(bot.send_photo.await_args.kwargs["caption_entities"][0].type, "bold")
        button = bot.send_photo.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual((button.url, button.icon_custom_emoji_id), ("https://example.com", "123"))
        row = await bc.get_broadcast(run, db=self.db)
        self.assertEqual((row["status"], row["total_recipients"], row["sent_ok"]), ("completed", 1, 1))
        self.assertEqual([r["id"] for r in await bc.list_scheduled(9, db=self.db)], [future])
        self.assertTrue(await bc.cancel_scheduled(future, db=self.db))
        self.assertFalse(await bc.cancel_scheduled(future, db=self.db))
        self.assertEqual((await bc.get_broadcast(future, db=self.db))["status"], "cancelled")

    async def test_two_connections_can_claim_a_schedule_only_once(self):
        now = config.utc_timestamp()
        bid = await bc.create_broadcast_record(self.draft, 0, scheduled_at=now + 60, db=self.db)
        second = Database(self.path)
        await second.connect()
        self.addAsyncCleanup(second.close)
        results = await asyncio.gather(
            bc.claim_scheduled(now + 61, db=self.db), bc.claim_scheduled(now + 61, db=second)
        )
        self.assertEqual([row["id"] for row in results if row], [bid])
        self.assertFalse(await bc.cancel_scheduled(bid, db=self.db))
        self.assertEqual(await bc.recover_stuck_broadcasts(db=self.db), 1)
        self.assertIsNone(await bc.claim_scheduled(now + 62, db=self.db))

    async def test_history_card_previews_media_without_sending_to_users(self):
        bid = await bc.create_broadcast_record(self.draft, 1, db=self.db)
        message = SimpleNamespace(answer=AsyncMock(), chat=SimpleNamespace(id=42))
        call = SimpleNamespace(data=f"bcu:open:rec:{bid}", from_user=SimpleNamespace(id=42),
                               answer=AsyncMock(), message=message, bot=SimpleNamespace(send_photo=AsyncMock()))
        with patch.object(bu.access, "is_admin", return_value=True), patch.object(bc, "get_db", return_value=self.db):
            await bu.cb_library_open(call, SimpleNamespace(update_data=AsyncMock()))
        call.bot.send_photo.assert_awaited_once()
        self.assertEqual(call.bot.send_photo.await_args.args, (42,))
        self.assertIn(f"bcu:copy:rec:{bid}", str(message.answer.await_args.kwargs["reply_markup"]))
        call.bot.send_photo.reset_mock()
        with patch.object(bu.access, "is_admin", return_value=False):
            await bu.cb_library_open(call, None)
        call.bot.send_photo.assert_not_awaited()

    async def test_copy_requires_explicit_confirmation_before_replacing_draft(self):
        bid = await bc.create_broadcast_record(self.draft, 1, db=self.db)
        data = {bu.DRAFT_KEY: bc.BroadcastDraft(text="Не потерять").to_state()}

        async def update_data(**changes):
            data.update(changes)

        state = SimpleNamespace(
            get_data=AsyncMock(side_effect=lambda: dict(data)), update_data=update_data,
            set_state=AsyncMock(),
        )
        message = SimpleNamespace(answer=AsyncMock())
        call = SimpleNamespace(data=f"bcu:copy:rec:{bid}",
                               from_user=SimpleNamespace(id=77, username="admin"),
                               answer=AsyncMock(), message=message)
        with patch.object(bu.access, "is_admin", return_value=True), patch.object(bc, "get_db", return_value=self.db):
            await bu.cb_library_open(call, state)
            await bu.cb_library_open(call, state)
            self.assertEqual(data[bu.DRAFT_KEY]["text"], "Не потерять")
            call.data = f"bcu:replace:rec:{bid}"
            await bu.cb_library_open(call, state)
        self.assert_same_content(bc.BroadcastDraft.from_state(data[bu.DRAFT_KEY]))
        self.assertEqual(data[bu.DRAFT_KEY]["author_id"], 77)
        self.assertEqual((await bc.get_broadcast(bid, db=self.db))["admin_id"], 42)

    async def test_schedule_confirmation_is_consumed_on_double_click(self):
        when = config.utc_timestamp() + 180
        data = {bu.DRAFT_KEY: self.draft.to_state(), "bcu_plan": ["token", when, self.draft.to_state()]}
        current_state = bu.BroadcastUI.waiting_schedule.state

        async def update_data(**changes):
            data.update(changes)

        async def set_state(value):
            nonlocal current_state
            current_state = value.state

        state = SimpleNamespace(get_data=AsyncMock(side_effect=lambda: dict(data)),
                               get_state=AsyncMock(side_effect=lambda: current_state),
                               update_data=update_data, set_state=set_state)
        call = SimpleNamespace(data="bcu:plan_go:token", from_user=SimpleNamespace(id=42),
                               answer=AsyncMock(), message=SimpleNamespace(answer=AsyncMock()))
        with patch.object(bu.access, "is_admin", return_value=True), patch.object(bc, "get_db", return_value=self.db):
            await asyncio.gather(bu.cb_schedule_save(call, state), bu.cb_schedule_save(call, state))
        rows = await bc.list_scheduled(9, db=self.db)
        self.assertEqual([r["scheduled_at"] for r in rows], [when])

    def test_schedule_time_is_local_and_rejects_bad_or_past_input(self):
        with patch.object(config, "APP_TZ", timezone(timedelta(hours=3))), patch.object(
            config, "utc_timestamp", return_value=0
        ):
            expected = int(datetime(2030, 5, 10, 15, 30, tzinfo=timezone.utc).timestamp())
            self.assertEqual(bc.scheduled_timestamp("10.05.2030 18:30"), expected)
            for value in ("31.02.2030 18:30", "01.01.1970 01:00", ""):
                with self.assertRaises(ValueError):
                    bc.scheduled_timestamp(value)


unittest.main()
