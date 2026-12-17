from __future__ import annotations

import contextlib
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from mo365_teams import brief, config, sink
from mo365_teams.cli import build_parser

LOCAL_TZ = datetime.now().astimezone().tzinfo
NOW = datetime(2026, 6, 15, 14, 0, tzinfo=LOCAL_TZ)


def _ts_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


class BriefCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = str(Path(self._tmp.name) / "sink.db")

        today_10 = NOW.replace(hour=10, minute=0)
        today_11 = NOW.replace(hour=11, minute=0)
        today_1115 = NOW.replace(hour=11, minute=15)
        today_12 = NOW.replace(hour=12, minute=0)
        today_1210 = NOW.replace(hour=12, minute=10)
        yesterday_16 = (NOW - timedelta(days=1)).replace(hour=16, minute=0)

        chats = [
            ("chat-alpha", "Project Alpha"),
            ("chat-beta", "Project Beta"),
            ("chat-dup-1", "Shared Title"),
            ("chat-dup-2", "Shared Title"),
        ]
        messages = [
            (
                "chat-alpha",
                "m-today-1",
                _ts_ms(today_10),
                "Alice",
                "oid-alice",
                0,
                0,
                "",
                "Daily standup 100% done",
                0,
                0,
            ),
            (
                "chat-alpha",
                "m-today-2",
                _ts_ms(today_11),
                "Bob",
                "oid-bob",
                0,
                1,
                "",
                "@me please review spec",
                2,
                0,
            ),
            (
                "chat-alpha",
                "m-today-reply",
                _ts_ms(today_1115),
                "Me",
                "oid-me",
                1,
                0,
                "m-today-2",
                "Reviewed",
                0,
                0,
            ),
            (
                "chat-beta",
                "m-today-3",
                _ts_ms(today_12),
                "Carol",
                "oid-carol",
                0,
                1,
                "",
                "@me check file_v1",
                1,
                0,
            ),
            (
                "chat-beta",
                "m-today-del-reply",
                _ts_ms(today_1210),
                "Me",
                "oid-me",
                1,
                0,
                "m-today-3",
                "Deleted reply",
                0,
                1,
            ),
            (
                "chat-alpha",
                "m-yest-1",
                _ts_ms(yesterday_16),
                "Alice",
                "oid-alice",
                0,
                1,
                "",
                "@me yesterday ping",
                3,
                0,
            ),
        ]

        with contextlib.closing(sink.open_sink_db(self.path)) as conn:
            with conn:
                conn.executemany(
                    "INSERT INTO chats(chat_id, title) VALUES (?, ?)",
                    chats,
                )
                conn.executemany(
                    """
                    INSERT INTO messages(
                        chat_id,
                        message_id,
                        sent_ts_ms,
                        sender_name,
                        sender_oid,
                        from_me,
                        mentions_me,
                        reply_to_id,
                        text_readable,
                        attachment_count,
                        deleted
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    messages,
                )

    def run_cli(self, action: str, *options: str) -> dict:
        args = build_parser().parse_args(["sink", action, *options])
        return brief.read(args, db_path=self.path, now=NOW)

    def test_day_today_and_yesterday(self) -> None:
        today = self.run_cli("brief", "--day", "today")
        self.assertEqual(len(today["rows"]), 4)

        yesterday = self.run_cli("brief", "--day", "yesterday")
        self.assertEqual(len(yesterday["rows"]), 1)
        self.assertIn("yesterday ping", str(yesterday["rows"][0]))

    def test_attention_mentions_only(self) -> None:
        res = self.run_cli("attention", "--day", "today")
        self.assertEqual(len(res["rows"]), 2)
        joined = " ".join(str(r) for r in res["rows"])
        self.assertIn("please review spec", joined)
        self.assertIn("check file_v1", joined)
        self.assertNotIn("Daily standup", joined)

    def test_pending_excludes_reply_and_keeps_deleted_reply(self) -> None:
        res = self.run_cli("pending", "--day", "today")
        self.assertEqual(len(res["rows"]), 1)
        self.assertIn("check file_v1", str(res["rows"][0]))

    def test_sender_filter(self) -> None:
        res = self.run_cli("brief", "--day", "today", "--sender", "Alice")
        self.assertEqual(len(res["rows"]), 1)
        self.assertIn("Daily standup", str(res["rows"][0]))

    def test_chat_filter_by_title_and_id(self) -> None:
        by_title = self.run_cli("brief", "--day", "today", "--chat", "Project Beta")
        by_id = self.run_cli("brief", "--day", "today", "--chat", "chat-beta")
        self.assertEqual(len(by_title["rows"]), 1)
        self.assertEqual(by_title["rows"], by_id["rows"])

    def test_files_filter(self) -> None:
        res = self.run_cli("brief", "--day", "today", "--files")
        self.assertEqual(len(res["rows"]), 2)

    def test_fields_and_limit(self) -> None:
        res = self.run_cli(
            "brief",
            "--day",
            "today",
            "--fields",
            "text,sender",
            "--limit",
            "2",
        )
        self.assertEqual(len(res["rows"]), 2)
        for row in res["rows"]:
            self.assertEqual(set(row.keys()), {"text", "sender", "truncated"})

    def test_contains_literal_sql_wildcards(self) -> None:
        percent = self.run_cli("brief", "--day", "today", "--contains", "%")
        self.assertEqual(len(percent["rows"]), 1)
        self.assertIn("100%", str(percent["rows"][0]))

        underscore = self.run_cli("brief", "--day", "today", "--contains", "file_v1")
        self.assertEqual(len(underscore["rows"]), 1)
        self.assertIn("file_v1", str(underscore["rows"][0]))

    def test_count_messages_attachments_and_senders(self) -> None:
        messages = self.run_cli("brief", "--day", "today", "--count", "messages")
        attachments = self.run_cli("brief", "--day", "today", "--count", "attachments")
        senders = self.run_cli("brief", "--day", "today", "--count", "senders")

        self.assertEqual(messages["count"], 4)
        self.assertEqual(attachments["count"], 3)
        self.assertEqual(senders["count"], 4)

    def test_ambiguous_chat_title_raises_cli_error(self) -> None:
        with self.assertRaises(config.CliError) as ctx:
            self.run_cli("brief", "--day", "today", "--chat", "Shared Title")
        self.assertEqual(ctx.exception.code, 2)

    def test_scope_decides_only_with_evidence(self):
        for scope, flag in [("Project Beta", "--chat"), ("Alice", "--sender")]:
            self.assertEqual(
                self.run_cli("brief", "--scope", scope)["rows"],
                self.run_cli("brief", flag, scope)["rows"],
            )
        with contextlib.closing(sink.open_sink_db(self.path)) as con:
            con.execute("INSERT INTO chats(chat_id,title) VALUES ('another','Alice')")
            con.commit()
        with self.assertRaises(config.CliError) as err:
            self.run_cli("brief", "--scope", "Alice")
        self.assertEqual(err.exception.code, 2)
        with self.assertRaises(config.CliError):
            self.run_cli("brief", "--scope", "Unknown")

    def test_budget_respects_actual_byte_count(self):
        import json

        def size(data):
            return (
                len(
                    json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
                )
                + 1
            )

        one = self.run_cli("brief", "--limit", "1")
        result = self.run_cli("brief", "--budget", str(size(one)))
        self.assertEqual(result, one)
        self.assertTrue(result["has_more"])
        with self.assertRaises(config.CliError):
            self.run_cli("brief", "--budget", "1")

    def test_no_default_claim_of_freshness(self):
        expired = self.run_cli("brief", "--max-age-sec", "900", "--count")
        self.assertTrue(expired["withheld"])
        self.assertNotIn("count", expired)
        self.assertNotIn("rows", expired)

    def test_local_clock_and_half_open_interval(self):
        result = self.run_cli(
            "brief", "--since", "2026-06-15T10:00", "--until", "2026-06-15T11:00"
        )
        self.assertEqual(len(result["rows"]), 1)
        self.assertTrue(result["rows"][0]["at"].startswith("2026-06-15T10:00"))
        self.assertEqual(
            self.run_cli("brief", "--day", "this-week", "--count")["count"], 4
        )
        self.assertEqual(
            self.run_cli("brief", "--day", "last-week", "--count")["count"], 1
        )

    def test_incomplete_identity_does_not_merge_people(self):
        with contextlib.closing(sink.open_sink_db(self.path)) as con:
            con.execute("UPDATE messages SET sender_oid='' WHERE message_id='m-yest-1'")
            con.commit()
        with self.assertRaises(config.CliError) as err:
            self.run_cli("brief", "--scope", "Alice")
        self.assertEqual(err.exception.code, 2)
        with self.assertRaises(config.CliError) as err:
            self.run_cli("brief", "--count", "senders")
        self.assertEqual(err.exception.payload["error"], "identity_incomplete")
        self.assertEqual(
            self.run_cli("brief", "--sender", "oid-alice", "--count")["count"], 1
        )

    def test_current_calendar_day_excludes_future_records(self):
        with contextlib.closing(sink.open_sink_db(self.path)) as con:
            con.execute(
                "UPDATE messages SET sent_ts_ms=? WHERE message_id='m-today-1'",
                (_ts_ms(NOW + timedelta(hours=1)),),
            )
            con.commit()
        self.assertEqual(self.run_cli("brief", "--day", "today", "--count")["count"], 3)

    def test_name_only_archive_scopes_to_name(self):
        with contextlib.closing(sink.open_sink_db(self.path)) as con:
            con.execute("UPDATE messages SET sender_oid=''")
            con.commit()
        self.assertEqual(
            self.run_cli("brief", "--scope", "Alice", "--count")["count"], 2
        )

    def test_scope_prefers_exact_chinese_names_before_suffix(self):
        with contextlib.closing(sink.open_sink_db(self.path)) as con:
            con.execute("UPDATE chats SET title='花园' WHERE chat_id='chat-alpha'")
            con.commit()
            result = self.run_cli("brief", "--scope", "花园里", "--count")
            self.assertEqual(result["scope"], {"chat": "花园"})
            con.execute("UPDATE chats SET title='花园里' WHERE chat_id='chat-beta'")
            con.commit()
            result = self.run_cli("brief", "--scope", "花园里", "--count")
            self.assertEqual(result["scope"], {"chat": "花园里"})
            self.assertEqual(result["count"], 1)

    def test_reply_in_another_account_or_chat_cannot_clear_pending(self):
        with contextlib.closing(sink.open_sink_db(self.path)) as con:
            con.executemany(
                "INSERT INTO messages(chat_id,message_id,account_upn,from_me,reply_to_id) VALUES(?,?,?,1,'m-today-3')",
                [
                    ("chat-beta", "r1", "other@example.invalid"),
                    ("chat-alpha", "r2", ""),
                ],
            )
            con.commit()
        self.assertEqual(
            self.run_cli("pending", "--day", "today", "--count")["count"], 1
        )

    def test_projection_and_literal_filter_do_not_accept_sql(self):
        with self.assertRaises(config.CliError):
            self.run_cli("brief", "--fields", "id,(SELECT 1)")
        self.assertEqual(
            self.run_cli("brief", "--contains", "' OR 1=1 --", "--count")["count"], 0
        )

    def test_date_and_duration_do_not_mix(self):
        with self.assertRaises(config.CliError):
            self.run_cli("brief", "--day", "today", "--since", "24h")

    def test_me_and_offset(self):
        result = self.run_cli("brief", "--me", "--fields", "id")
        self.assertEqual(result["rows"], [{"id": "m-today-reply"}])
        all_rows = self.run_cli("brief", "--fields", "id")["rows"]
        self.assertEqual(
            self.run_cli("brief", "--offset", "1", "--limit", "1", "--fields", "id")[
                "rows"
            ],
            all_rows[1:2],
        )
