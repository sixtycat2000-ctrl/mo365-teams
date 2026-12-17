"""Exercise offline conditional and grouped reads, including the CLI boundary."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
from mo365_teams import batch, config, sink


class RepeatReads(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = os.path.join(temp.name, "sink.db")
        self.con = sink.open_sink_db(self.path)
        self.addCleanup(self.con.close)
        now = sink._now_iso()
        self.con.execute("INSERT INTO sync_runs(started_at,finished_at,mode,status) VALUES (?,?,'scheduled','ok')",
                         (now, now))
        self.con.execute("INSERT INTO messages(chat_id,message_id,sent_ts_ms,text_readable) VALUES ('chat','1',?,'你好')",
                         (int(time.time()*1000),))
        self.con.commit()

    def read(self, **kwargs):
        return sink.sink_recent(db_path=self.path, compact=True, **kwargs)

    def test_preview_invalidation(self):
        self.assertNotIn("etag", self.read())
        tag = self.read(etag=True)["etag"]
        hit = self.read(if_none_match=tag)
        self.assertTrue(hit["unchanged"])
        self.assertNotIn("rows", hit)
        self.con.execute("UPDATE messages SET text_readable='edited'")
        self.con.commit()
        edit = self.read(if_none_match=tag)
        self.assertFalse(edit["unchanged"])
        self.assertNotEqual(edit["etag"], tag)
        self.con.execute("UPDATE messages SET deleted=1")
        self.con.commit()
        deleted = self.read(if_none_match=edit["etag"])
        self.assertFalse(deleted["unchanged"])
        self.assertEqual(deleted["rows"], [])

    def test_new_older_page_invalidates_even_with_identical_top_row(self):
        first = self.read(limit=1, etag=True)
        self.con.execute("INSERT INTO messages(chat_id,message_id,sent_ts_ms) VALUES ('chat','0',?)",
                         (int(time.time()*1000)-60000,))
        self.con.commit()
        updated = self.read(limit=1, if_none_match=first["etag"])
        self.assertEqual(first["rows"], updated["rows"])
        self.assertFalse(updated["unchanged"])
        self.assertTrue(updated["next_cursor"])

    def test_health_beats_etag(self):
        tag = self.read(etag=True)["etag"]
        self.con.execute("UPDATE sync_runs SET status='partial'")
        self.con.commit()
        self.assertEqual(self.read(if_none_match=tag)["freshness"], "unhealthy")
        denied = self.read(if_none_match=tag, max_age_sec=900)
        self.assertTrue(denied["withheld"])
        self.assertNotIn("etag", denied)
        self.assertNotIn("unchanged", denied)
        self.assertEqual(denied["rows"], [])

    def test_batch_uses_one_snapshot_without_auth(self):
        with patch.object(sink.auth, "load_accounts", side_effect=AssertionError("auth")), \
             patch("socket.socket.connect", side_effect=AssertionError("network")), \
             patch.object(sink, "open_sink_db", wraps=sink.open_sink_db) as opened:
            result = sink.sink_batch(b'[{"chat":"chat"},{"mentions":true}]', self.path)
            opened.assert_called_once_with(self.path, read_only=True)
            self.assertEqual([r["count"] for r in result["results"]], [1, 0])
        request = [{"if_none_match": result["results"][0]["etag"], "chat": "chat"}]
        self.assertTrue(sink.sink_batch(json.dumps(request).encode(), self.path)["results"][0]["unchanged"])

    def test_batch_input_contract(self):
        for raw in (b'[]', b'[{"limit":true}]', b'[{"limit":2,"limit":3}]',
                    b'[{"since":" "}]', b'[{"cmd":"send"}]', b'[{"chat":"\\ud800"}]',
                    b'[{"limit":200,"chars":2000}]', b' ' * 65537, b'['*2000,
                    json.dumps([{"limit":1}]*33).encode(), json.dumps([{}]*26).encode()):
            with self.assertRaises(ValueError):
                batch.parse_batch(raw)
        for query in (b'{"cursor":"?"}', b'{"since":"99999999999d"}'):
            with self.assertRaises(config.CliError) as exc:
                sink.sink_batch(b'[{},'+query+b']', self.path)
            self.assertEqual(exc.exception.payload["index"], 1)

    def test_cli_stdin_and_conditional(self):
        def invoke(*args, raw=b"", code=0):
            proc = subprocess.run([sys.executable, "-m", "mo365_teams", "sink", *args],
                                  input=raw, capture_output=True, timeout=10,
                                  env=dict(os.environ, PYTHONPATH=str(SRC), MO365_TEAMS_SINK_DB=self.path))
            self.assertEqual(proc.returncode, code, proc.stderr)
            return json.loads(proc.stdout)
        tag = invoke("recent", "--compact", "--etag")["etag"]
        self.assertTrue(invoke("recent", "--if-none-match", tag)["unchanged"])
        self.assertEqual(invoke("batch", raw=b'[{}]')["results"][0]["etag"], tag)
        self.assertEqual(invoke("batch", raw=b'[{},{"limit":-1}]', code=1)["error"], "batch")
