import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mo365_teams import config, sink
from mo365_teams.cadence import interval_minutes, replay


class OfflineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = os.path.join(temp.name, "sink.db")
        lock = patch.object(sink, "SINK_LOCK_PATH", os.path.join(temp.name, "sync.lock"))
        lock.start()
        self.addCleanup(lock.stop)
        self.con = sink.open_sink_db(self.path)
        self.addCleanup(self.con.close)
        self.con.execute("INSERT INTO sync_runs(started_at,mode,status) VALUES (?, 'scheduled','ok')",
                         (sink._now_iso(),))
        self.con.commit()

    def test_skip_before_auth(self):
        with patch.object(sink.auth, "load_accounts", side_effect=AssertionError("unexpected login")):
            result = sink.run_sink_sync(scheduled=True, adaptive=True, db_path=self.path)
            self.assertEqual(result["status"], "skipped_quiet")
            self.assertEqual(result["api_calls"], 0)
            self.assertEqual(self.con.execute("SELECT count(*) FROM sync_runs").fetchone()[0], 1)

    def test_bypasses_and_retry(self):
        for options in ({}, {"scheduled": True, "force": True}, {"scheduled": True, "reconcile_hours": 1}):
            with patch.object(sink.auth, "load_accounts", side_effect=config.CliError({"error": "mock"})):
                with self.assertRaises(config.CliError):
                    sink.run_sink_sync(adaptive=True, db_path=self.path, **options)
            self.assertTrue(sink._poll_plan(self.con, time.time())["due"])
            self.con.execute("DELETE FROM sync_runs WHERE status='error'")
            self.con.commit()

    def test_due_scheduled_sync_runs_and_records_success(self):
        self.con.execute("DELETE FROM sync_runs")
        self.con.commit()
        session = MagicMock()
        session.account = {"upn": "mock@example.com"}
        session.profiles = {}
        session.iter_pages.return_value = [[]]
        with patch.object(sink.auth, "load_accounts", return_value=[]), \
             patch.object(sink.sess_mod, "current_session", return_value=session), \
             patch.object(sink.sess_mod, "fetch_conversation_folders", return_value=[]):
            result = sink.run_sink_sync(scheduled=True, adaptive=True, db_path=self.path)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["api_calls"], 2)
        self.assertFalse(sink._poll_plan(self.con, time.time())["due"])

    def test_pagination_and_compact_roundtrip(self):
        from bench_agent import decode_compact
        now = int(time.time()*1000)
        self.con.executemany("INSERT INTO messages(chat_id,message_id,sent_ts_ms) VALUES (?,?,?)",
                             [(c, str(i), now - i//3) for c in ("a", "聊天") for i in range(10)])
        self.con.commit()
        with patch.object(sink.auth, "load_accounts", side_effect=AssertionError("login")), \
             patch("socket.socket.connect", side_effect=AssertionError("network")):
            expected = sink.sink_recent(db_path=self.path, limit=100)["messages"]
            cursor, actual = "", []
            for _ in range(10):
                result = sink.sink_recent(db_path=self.path, cursor=cursor, compact=True, limit=3)
                actual.extend(decode_compact(result))
                cursor = result["next_cursor"]
                if not cursor:
                    break
        self.assertEqual(actual, expected)
        self.assertEqual(len(actual), 20)
        for token in ["!?", "W10=", "x"*8193]:
            with self.assertRaises(config.CliError):
                sink.sink_recent(db_path=self.path, cursor=token)

    def test_age_gate_never_silently_serves_stale_rows(self):
        now = int(time.time()*1000)
        self.con.execute("INSERT INTO messages(chat_id,message_id,sent_ts_ms) VALUES ('a','1',?)", (now,))
        for status, started, state in [
                ("ok", sink._now_iso(), "fresh"), ("partial", sink._now_iso(), "unhealthy"),
                ("ok", "2024-01-02T00:00:00Z", "stale"), ("ok", "2099-01-01T00:00:00Z", "unknown")]:
            self.con.execute("UPDATE sync_runs SET status=?, started_at=?, finished_at=?", (status, started, started))
            self.con.commit()
            result = sink.sink_recent(db_path=self.path, max_age_sec=900)
            self.assertEqual(result["freshness"], state)
            self.assertEqual(result["withheld"], state != "fresh")
            self.assertEqual(result["count"], int(state == "fresh"))
            self.assertEqual(sink.sink_recent(db_path=self.path)["count"], 1)

    def test_adaptive_metadata_budget(self):
        session = MagicMock()
        session.account = {"upn": "mock@example.com"}
        session.iter_pages.return_value = [[{"id": "a"}]]
        session.summarize.side_effect = lambda _: dict(id="a", kind="1:1", other_oid="oid",
            title="", topic="", email="", unread=False)
        def hydrate(rows):
            for row in rows:
                session.profiles[row["other_oid"]] = {}
                row["title"] = "fallback"
        session.hydrate.side_effect = hydrate
        folders = [{"id": "f", "name": "Folder", "folder_type": "UserCreated",
                    "is_favorite": False, "conversation_ids": ["a"]}]
        with patch.object(sink.auth, "load_accounts", return_value=[]), \
             patch.object(sink.sess_mod, "current_session", return_value=session), \
             patch.object(sink.sess_mod, "fetch_conversation_folders", return_value=folders) as fetch:
            for index in range(3):
                self.con.execute("DELETE FROM sync_runs")
                self.con.commit()
                session.profiles = {}
                result = sink.run_sink_sync(scheduled=index < 2, adaptive=True, db_path=self.path)
                self.assertEqual(result["api_calls"], (3, 1, 3)[index])
                self.assertEqual(result["profile_lookups_skipped"], int(index == 1))
                self.assertEqual(result["folder_cache_hit"], index == 1)
                self.assertEqual(tuple(self.con.execute("SELECT title,folder_name FROM chats").fetchone()),
                                 ("fallback", "Folder"))
            self.assertEqual(fetch.call_count, 2)

    def test_recent(self):
        now = int(time.time()*1000)
        self.con.executemany("INSERT INTO messages(chat_id,message_id,sent_ts_ms,text_readable,mentions_me,deleted) VALUES (?,?,?,?,?,?)",
                             [("a","1",now-1,"旧",0,0), ("a","2",now,"你好世界",1,0),
                              ("a","3",now+1,"hidden",1,1), ("b","4",now-2,"other",1,0)])
        self.con.commit()
        recent = sink.sink_recent(chat="a", limit=1, chars=2, db_path=self.path)
        self.assertTrue(recent["has_more"])
        self.assertEqual(recent["messages"][0]["text"], "你好")
        self.assertTrue(recent["messages"][0]["truncated"])
        self.assertEqual(sink.sink_recent(chat="a", mentions=True, db_path=self.path)["count"], 1)
        self.assertEqual(sink.sink_recent(chat="missing", db_path=self.path)["count"], 0)

    def test_schedule_preview(self):
        self.assertTrue(sink.sink_schedule("install", adaptive=True, dry_run=True)["adaptive"])
        with self.assertRaises(config.CliError):
            sink.sink_schedule("install", interval_sec=300, adaptive=True, dry_run=True)


class TestIntervalMinutes(unittest.TestCase):
    def test_cold_start_returns_15_minutes(self):
        now = datetime(2026, 4, 15, 12, 0, 0).timestamp()
        self.assertEqual(interval_minutes([], now), 15)

    def test_recent_event_within_30_minutes_returns_15_minutes(self):
        now_dt = datetime(2026, 4, 15, 12, 0, 0)
        recent_event = (now_dt - timedelta(minutes=10)).timestamp()
        self.assertEqual(interval_minutes([recent_event], now_dt.timestamp()), 15)

    def test_quiet_0300_with_28_days_of_noon_activity_returns_60_minutes(self):
        now_dt = datetime(2026, 4, 15, 3, 0, 0)
        events = [
            (now_dt - timedelta(days=days_ago))
            .replace(hour=12, minute=0, second=0, microsecond=0)
            .timestamp()
            for days_ago in range(28, 0, -1)
        ]
        self.assertEqual(interval_minutes(events, now_dt.timestamp()), 60)

    def test_replay_no_lookahead_and_tail(self):
        start = datetime(2026, 4, 15, 3).timestamp()
        events = [start - d*86400 + 9*3600 for d in range(28, 0, -1)]
        report = replay(events + [start+60], start, start+900)
        self.assertEqual(report["messages"], 1)
        self.assertEqual(report["fixed"]["max_min"], 14)
        self.assertEqual(report["adaptive"]["max_min"], 59)
        self.assertEqual(report["night_120"]["max_min"], 119)
        self.assertFalse(report["comparison"]["meets_target"])

    def test_empty_window(self):
        report = replay([], 0, 3600)
        self.assertEqual(report["adaptive"]["polls"], 4)
        self.assertIsNone(report["adaptive"]["p95_min"])
        self.assertFalse(report["comparison"]["meets_target"])
