"""Exercise actual command parsing and dispatch, with no real Teams requests."""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ms_teams import auth, cli, commands, config, session, sink


class IntentTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = os.path.join(temp.name, "fixture.db")
        self.con = sink.open_sink_db(self.path)
        self.addCleanup(self.con.close)
        self.con.executemany(
            "INSERT INTO chats(chat_id,title) VALUES (?,?)",
            [("c", "项目群"), ("d", "采购")],
        )
        stamp = sink._now_iso()
        self.con.execute(
            "INSERT INTO sync_runs(started_at,finished_at,mode,status) VALUES (?,?,'scheduled','ok')",
            (stamp, stamp),
        )
        base = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        self.con.executemany(
            """INSERT INTO messages(chat_id,message_id,sent_ts_ms,text_readable,sender_name,
                    from_me,mentions_me,attachment_count,link_count,reply_to_id)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
            [
                (
                    cid,
                    str(i),
                    int((base - timedelta(days=days)).timestamp() * 1000),
                    text,
                    author,
                    int(author == "me"),
                    mention,
                    files,
                    links,
                    reply,
                )
                for i, (
                    cid,
                    days,
                    text,
                    author,
                    mention,
                    files,
                    links,
                    reply,
                ) in enumerate(
                    [
                        ("c", 1, "预算 100% OKR", "Alice", 1, 2, 1, ""),
                        ("c", 1, "OKR预算调整", "Alice", 1, 0, 1, ""),
                        ("c", 0, "已确认", "me", 0, 0, 0, "1"),
                        ("c", 0, "OKR 预算", "Alice", 0, 2, 0, ""),
                        ("d", 1, "预算", "Bob", 1, 4, 0, ""),
                        ("d", 1, "OKR", "Alice", 0, 1, 0, ""),
                    ],
                    1,
                )
            ],
        )
        self.con.commit()
        for p in (
            patch.object(sink, "SINK_DB_PATH", self.path),
            patch.object(
                auth,
                "load_accounts",
                side_effect=AssertionError("unexpected authentication"),
            ),
            patch(
                "socket.socket.connect",
                side_effect=AssertionError("unexpected network"),
            ),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(config.STATE.reset_from_env)

    def invoke(self, *args, code=0, raw=False):
        out = io.StringIO()
        with (
            redirect_stdout(out),
            redirect_stderr(out),
            self.assertRaises(SystemExit) as caught,
        ):
            cli.main(list(args))
        self.assertEqual(caught.exception.code, code, out.getvalue())
        return out.getvalue() if raw else json.loads(out.getvalue())

    def test_combination(self):
        opts = [
            "--from",
            "Alice",
            "--in",
            "项目群",
            "--yesterday",
            "--has",
            "file",
            "--has",
            "link",
            "--offline",
        ]
        result = self.invoke("messages", *opts, "--contains", "预算", "--count")
        self.assertEqual(
            (result["source"], result["count"], result["api_calls"]), ("archive", 1, 0)
        )
        self.assertEqual(
            self.invoke("search", "OKR", *opts, "--count", "files")["count"], 2
        )
        self.assertEqual(
            self.invoke("search", "预算", *opts, "--fields", "text")["rows"][0]["text"],
            "预算 100% OKR",
        )
        self.assertEqual(self.invoke("search", "100%", "--count")["count"], 1)
        self.assertEqual(self.invoke("search", "预算调整", "--count")["count"], 1)
        self.assertEqual(
            self.invoke("messages", "--from", "me", "--today", "--count")["count"], 1
        )

    def test_mentions_pending_and_group_totals(self):
        self.assertEqual(
            self.invoke("mentions", "--yesterday", "--count", "senders")["count"], 2
        )
        self.assertEqual(
            self.invoke("pending", "--scope", "项目群", "--yesterday", "--count")[
                "count"
            ],
            1,
        )
        self.assertEqual(
            self.invoke("stats", "--yesterday")["summary"]["attachments"], 7
        )
        self.assertEqual(
            self.invoke("stats", "--by", "day", "--since", "7d")["rows"][0]["messages"],
            2,
        )
        self.assertEqual(
            self.invoke(
                "messages", "--by", "person", "--count", "files", "--yesterday"
            )["rows"][0]["sender"],
            "Bob",
        )
        self.assertEqual(
            self.invoke("mentions", "--by", "chat", "--count", "--limit", "1")["rows"][
                0
            ]["title"],
            "项目群",
        )
        self.assertIn(
            "Archive", self.invoke("stats", "--by", "day", "--output", "text", raw=True)
        )

    def test_freshness_and_validation(self):
        self.assertFalse(self.invoke("messages", "--max-age", "15m")["withheld"])
        self.con.execute("UPDATE sync_runs SET status='partial'")
        self.con.commit()
        r = self.invoke("stats", "--max-age", "2h")
        self.assertTrue(r["withheld"])
        self.assertNotIn("summary", r)
        for opts in (
            ["--today", "--since", "2h"],
            ["--live", "--max-age", "2h"],
            ["--account", "X"],
            ["--live", "--scope", "A", "--from", "B"],
            ["--fields", "text", "--count"],
            ["--live", "--by", "chat", "--fields", "text"],
        ):
            self.assertEqual(self.invoke("messages", *opts, code=1)["error"], "options")
        for opts in (
            ["--today", "--yesterday"],
            ["--live", "--offline"],
            ["--max-age", "3z"],
        ):
            self.invoke("messages", *opts, code=2, raw=True)

    def test_bounded_live_sample_does_not_open_archive(self):
        client = MagicMock(account={"upn": "example@invalid.test"}, me="self")
        client.iter_pages.return_value = iter([[{"id": "c"}]])
        client.summarize.return_value = {"id": "c", "title": "项目群"}
        page = (
            [
                {
                    "id": "1797345600000",
                    "content": "Alice said roadmap",
                    "imdisplayname": "Alice",
                    "messagetype": "Text",
                }
            ],
            "next",
        )
        with (
            patch.object(auth, "load_accounts", return_value=[]),
            patch.object(session, "current_session", return_value=client),
            patch.object(sink, "_fetch_raw_message_page", return_value=page) as fetch,
            patch.object(sink, "open_sink_db", side_effect=AssertionError("disk")),
        ):
            result = self.invoke(
                "search",
                "roadmap",
                "--from",
                "Alice",
                "--in",
                "项目群",
                "--live",
                "--count",
            )
            self.assertEqual(result["count"], 1)
            self.assertTrue(result["more_history"])
            self.assertEqual((result["coverage"], result["source"]), ("sample", "live"))
            fetch.assert_called_once()
        self.assertEqual(
            self.con.execute("SELECT count(*) FROM messages").fetchone()[0], 6
        )

    def test_aliases_and_writes_only_parse(self):
        parser = cli.build_parser()
        for modern, legacy in [
            ("sync", "sink sync"),
            ("sync status", "sink schedule status"),
            ("sync enable --adaptive", "sink schedule install --adaptive"),
            ("sync disable", "sink schedule uninstall"),
            ("sync savings --since 7d", "sink savings --days 7"),
            ("sync simulate --since 2w", "sink cadence --days 14"),
            ("archive backfill --since 90d", "sink backfill --days 90"),
            ("auth status", "whoami"),
            ("auth refresh --dry-run", "refresh --dry-run"),
            ("archive doctor", "sink doctor"),
            ("status", "sink status"),
            ("doctor", "sink doctor"),
            ("meetings --today", "calendar --today"),
            ("meetings tabs --chat c", "meeting-tabs --chat c"),
            ("groups", "chats --groups-only"),
            (
                "groups create --person Alice --dry-run",
                "group-create --person Alice --dry-run",
            ),
            (
                "files download --chat c --message 123 --dry-run",
                "download --chat c --message 123 --dry-run",
            ),
            ("chats members --chat c", "members --chat c"),
        ]:
            self.assertEqual(
                vars(parser.parse_args(modern.split())),
                vars(parser.parse_args(legacy.split())),
                modern,
            )
        live = parser.parse_args(["search", "--chat", "c", "--query", "foo=bar"])
        self.assertIs(live.func, commands.cmd_search)
        self.assertEqual(live.cmd, "search")
        self.assertEqual(
            parser.parse_args(["send", "--text", "sync disable", "--dry-run"]).text,
            "sync disable",
        )
        self.assertTrue(
            self.invoke("sync", "enable", "--adaptive", "--dry-run")["adaptive"]
        )
        self.assertIn("simulate", self.invoke("help", "sync", raw=True))
        self.assertIn("--today", self.invoke("help", "messages", raw=True))
