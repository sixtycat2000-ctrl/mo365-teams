import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ms_teams import cli, commands, config, ledger, session, sink


class Portfolio(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = os.path.join(d.name, "s.db")
        self.path = path
        for p in [
            patch.object(sink, "SINK_DB_PATH", path),
            patch.object(sink, "SINK_LOCK_PATH", path + ".lock"),
            patch("socket.socket.connect", side_effect=AssertionError("network")),
        ]:
            p.start()
            self.addCleanup(p.stop)
        self.c = sink.open_sink_db()
        self.addCleanup(self.c.close)
        self.c.executemany(
            "INSERT INTO chats(chat_id,title,account_upn) VALUES (?,?,?)",
            [("a", "Atlas delivery", "me"), ("b", "Elsewhere", "me")],
        )
        self.c.commit()

    def invoke(self, *args, code=0):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as e:
            cli.main(list(args))
        self.assertEqual(e.exception.code, code, out.getvalue())
        return json.loads(out.getvalue())

    def insert(self, i, chat="a", mine=0, parent="", mention=0):
        self.c.execute(
            """INSERT INTO messages(chat_id,message_id,account_upn,text_readable,from_me,reply_to_id,mentions_me,sent_ts_ms)
        VALUES(?,?,'me','发布',?,?,?,?)""",
            (chat, str(i), mine, parent, mention, int(time.time() * 1000) - 20),
        )
        self.c.commit()

    def test_cursor(self):
        cur = self.invoke("watch", "--timeout", "0")["next_cursor"]
        self.insert(1)
        self.insert(2, mention=1)
        r = self.invoke(
            "events", "--mentions", "--in", "Atlas delivery", "--since-cursor", cur
        )
        self.assertEqual([x["id"] for x in r["events"]], ["2"])
        self.assertNotIn("发布", str(r))
        self.c.execute("UPDATE messages SET synced_at='newer'")
        self.c.commit()
        self.assertFalse(
            self.invoke("events", "--since-cursor", r["next_cursor"])["events"]
        )
        self.c.execute("UPDATE messages SET deleted=1 WHERE message_id='1'")
        self.c.execute(
            "UPDATE messages SET text_readable='updated' WHERE message_id='2'"
        )
        self.c.commit()
        one = self.invoke("events", "--limit", "1", "--since-cursor", r["next_cursor"])
        self.assertTrue(one["has_more"])
        self.assertEqual(one["events"][0]["kind"], "deleted")
        self.assertEqual(
            self.invoke("events", "--since-cursor", one["next_cursor"])["events"][0][
                "kind"
            ],
            "updated",
        )
        self.assertEqual(
            self.invoke("events", "--since-cursor", cur, "--account", "other", code=1)[
                "error"
            ],
            "invalid_cursor",
        )

    def test_focus_and_preferences(self):
        self.insert(1, mine=1)
        self.insert(2, parent="1")
        self.insert(3, chat="b", mention=1)
        self.insert(4, chat="b", mine=1, parent="3")
        ledger.record(type("Args", (), {"agent": "tester"})(), "me", "b", "4", "3")
        self.assertEqual([r["chat"] for r in self.invoke("preferences")["rows"]], ["a"])
        self.assertEqual(
            self.invoke("messages", "atlas", "--since", "7d", "--count")["count"], 2
        )
        self.assertEqual(
            self.invoke("messages", "--replies-to-me")["rows"][0]["text"], "发布"
        )
        focus = self.invoke("today")
        self.assertEqual(focus["rows"][0]["id"], "2")
        self.assertIn("reply_to_me", focus["rows"][0]["reasons"])
        self.assertEqual(
            self.invoke("activity", "--agent", "--replies")["agent_replies"], 1
        )

    def test_labels_never_in_payload(self):
        client = MagicMock()
        client.account = {"upn": "me", "ic3": {"token": "mock"}}
        client.my_name = "Tester"
        target = {
            "_session": client,
            "kind": "chat",
            "id": "48:notes",
            "title": "Notes",
        }
        with (
            patch.object(commands, "load_accounts", return_value=[]),
            patch.object(commands, "resolve_chats", return_value=[target]) as resolve,
            patch.object(commands, "current_session", return_value=client),
            patch.object(
                session, "request_json", return_value=(201, b'{"id":"42"}')
            ) as post,
        ):
            self.invoke("send", "me", "hello", "--agent", "private-worker", "--dry-run")
            self.assertFalse(post.called)
            self.assertFalse(self.invoke("activity")["accepted"])
            self.invoke("send", "me", "hello", "--agent", "private-worker")
            self.assertEqual(resolve.call_args.args[-1], "48:notes")
            self.assertNotIn("private-worker", str(post.call_args))
            self.assertEqual(
                post.call_args.kwargs["payload"]["content"], "<p>hello</p>"
            )
            self.invoke(
                "reply",
                "--chat",
                "c@thread.tacv2",
                "--message",
                "12",
                "--text",
                "hello",
                "--agent",
                "private-worker",
            )
            self.assertNotIn("private-worker", str(post.call_args))
            self.assertEqual(
                self.invoke("activity", "--agent", "private-worker")["accepted"], 2
            )
            self.assertEqual(
                self.invoke("activity", "--agent", "--replies")["accepted"], 1
            )
            post.return_value = (500, b"{}")
            with self.assertRaises(config.CliError):
                commands.cmd_send(
                    cli.build_parser().parse_args(
                        ["send", "me", "test", "--agent", "fake"]
                    )
                )
            self.assertEqual(self.invoke("activity")["accepted"], 2)

    def test_recovery_and_shadow(self):
        self.c.execute(
            "UPDATE chats SET sync_high_watermark_id='10',last_message_id='10'"
        )
        self.c.execute(
            "INSERT INTO sync_runs(started_at,mode,status,account_upn) VALUES('2024-01-01T00:00:00Z','scheduled','ok','me')"
        )
        self.c.commit()
        client = MagicMock()
        client.account = {"upn": "me"}
        client.me = "me"
        client.profiles = {}
        client.iter_pages.side_effect = lambda **kw: iter(
            [[{"id": "a"}], [{"id": "b"}]]
        )
        client.summarize.side_effect = lambda x: dict(
            id=x["id"],
            kind="chat",
            other_oid="",
            title="group",
            topic="",
            email="",
            unread=False,
            last_message_id="10" if x["id"] == "a" else "20",
        )
        with (
            patch.object(sink.auth, "load_accounts", return_value=[]),
            patch.object(session, "current_session", return_value=client),
            patch.object(session, "fetch_conversation_folders", return_value=[]),
            patch.object(
                sink,
                "_fetch_raw_message_page",
                side_effect=[
                    ([{"id": "20"}], "startTime=11"),
                    ([{"id": "11"}, {"id": "10"}], None),
                ],
            ) as fetch,
        ):
            r = sink.run_sink_sync(
                scheduled=True, adaptive=True, max_msg_pages_per_chat=1
            )
            self.assertEqual(r["status"], "partial")
            self.assertEqual(
                r["pagination_shadow"],
                dict(
                    pages=2,
                    first_changed=0,
                    later_changed=1,
                    later_pulls=1,
                    recovery=True,
                    gaps=1,
                ),
            )
            self.assertEqual(
                self.c.execute(
                    "select sync_high_watermark_id from chats where chat_id='b'"
                ).fetchone()[0],
                "10",
            )
            r = sink.run_sink_sync(
                scheduled=True, adaptive=True, max_msg_pages_per_chat=1
            )
            self.assertEqual(fetch.call_args.kwargs["cursor"], "startTime=11")
            self.assertEqual(r["status"], "ok")
            self.assertEqual(
                self.c.execute(
                    "select sync_high_watermark_id from chats where chat_id='b'"
                ).fetchone()[0],
                "20",
            )
            self.assertEqual(
                self.c.execute("select count(*) from messages").fetchone()[0], 2
            )
            self.assertEqual(
                self.c.execute("select count(*) from catchup").fetchone()[0], 0
            )

    def test_partial_read_ranks_only_unique_participation(self):
        self.c.execute("UPDATE chats SET title='Atlas design' WHERE chat_id='b'")
        self.c.commit()
        self.insert(1, "a", mine=1)
        result = self.invoke("messages", "Atlas", "--count")
        self.assertEqual(result["scope"]["chat"], "Atlas delivery")
        self.assertEqual(result["scope"]["candidates"], 2)
        self.assertEqual(result["count"], 1)
        self.assertEqual(self.invoke("preferences", "Atlas")["rows"][0]["chat"], "a")
        self.insert(2, "b", mine=1)
        self.assertEqual(self.invoke("messages", "Atlas", code=2)["error"], "ambiguous")
        self.assertEqual(
            self.invoke("messages", "--in", "Atlas delivery", "--count")["count"], 1
        )

    def test_classify_retries_and_observation(self):
        from ms_teams import http, usage

        def run(**kw):
            http.request_json("https://example.test/users/ME/conversations", "mock")
            http.request_json(
                "https://example.test/users/ME/conversations/id/messages", "mock"
            )
            return {"status": "ok", "api_calls": 2}

        with (
            patch(
                "urllib.request.urlopen",
                side_effect=[TimeoutError(), MagicMock(), MagicMock()],
            ),
            patch("time.sleep"),
        ):
            r = usage.measure(run, self.path, int(time.time()), adaptive=True)
        self.assertEqual(r["attempts_by_purpose"], {"chat_list": 2, "messages": 1})
        self.assertEqual(
            usage.report(self.path)["measured"]["api_attempts_by_purpose"],
            r["attempts_by_purpose"],
        )

    def test_manual_override_and_missing_id(self):
        from ms_teams.cli import build_parser

        parser = build_parser()
        with patch.dict(os.environ, {"MS_TEAMS_AGENT": "agy"}):
            ledger.record(parser.parse_args(["send", "me", "hello"]), "me", "a", None)
            ledger.record(
                parser.parse_args(["send", "me", "manual", "--manual"]), "me", "a", "2"
            )
        self.assertEqual(self.invoke("activity")["accepted"], 2)
        self.assertEqual(self.invoke("activity", "--agent", "agy")["accepted"], 1)
        self.assertEqual(self.invoke("activity", "--agent")["rows"][0]["missing_id"], 1)

    def test_no_events_for_rolled_back_changes(self):
        self.c.execute(
            "INSERT INTO messages(chat_id,message_id,account_upn) VALUES('a','1','me')"
        )
        self.c.rollback()
        self.assertFalse(self.invoke("events")["events"])

    def test_only_structured_commands_accept_chinese_arguments(self):
        self.insert(1, mine=1)
        self.assertEqual(
            self.invoke("messages", "Atlas", "--since", "7d", "--count")["count"], 1
        )
        self.assertEqual(self.invoke("search", "发布", "--count")["count"], 1)
        parser = cli.build_parser()
        for args in (
            ["今天有什么需要关注的"],
            ["今天有什么需要关注"],
            ["常用群"],
            ["谁回复了我"],
            ["今天谁回复了我"],
            ["今天谁@了我"],
            ["今天谁提到了我"],
            ["Atlas 最近7天有多少条消息？"],
            ["回复我自己", "OK"],
            ["发给我自己", "OK"],
            ["发给", "小王", "OK"],
        ):
            with (
                self.subTest(args=args),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as err,
            ):
                parser.parse_args(args)
            self.assertEqual(err.exception.code, 2)
        cmd = parser.parse_args(["send", "小王", "今天谁回复了我？"])
        self.assertEqual((cmd.recipient, cmd.body), ("小王", "今天谁回复了我？"))

    def test_latest_watch_can_see_commit_without_event_replay(self):
        import threading

        def writer():
            import sqlite3

            with sqlite3.connect(self.path) as c:
                c.execute(
                    "INSERT INTO messages(chat_id,message_id,account_upn,mentions_me) VALUES('a','99','me',1)"
                )
            c.close()

        timer = threading.Timer(0.15, writer)
        timer.start()
        try:
            r = self.invoke("watch", "--mentions", "--timeout", "3")
            self.assertEqual([row["id"] for row in r["events"]], ["99"])
            self.assertEqual(
                self.invoke("events", "--since-cursor", r["next_cursor"])["events"], []
            )
        finally:
            timer.join()

    def test_ledger_failure_cannot_retry_an_accepted_send(self):
        with patch.object(sink, "open_sink_db", side_effect=OSError("disk")):
            r = ledger.record(
                cli.build_parser().parse_args(["send", "me", "hi", "--agent", "codex"]),
                "me",
                "a",
                "123",
            )
        self.assertFalse(r["recorded"])
        self.assertIn("Do not resend", r["warning"])
