import os
import plistlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from mo365_teams import config, http, sink, usage


class MeterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = os.path.join(tmp.name, "sink.db")
        self.now = 1800000000
        con = sink.open_sink_db(self.db)
        con.execute(
            "INSERT INTO sync_runs(started_at,mode,status,api_calls) VALUES (?,'scheduled','ok',8)",
            (usage._utc(self.now - 7 * 86400),),
        )
        con.commit()
        con.close()

    def tick(self, func, t=0):
        with patch.object(usage.time, "time", return_value=self.now + t):
            return usage.measure(func, self.db, self.now, adaptive=True)

    def test_measured_and_estimated_are_separate(self):
        r = usage.report(self.db, 7, activated=self.now, now=self.now)
        self.assertIsNone(r["estimate"]["saved_pct"])
        self.assertEqual(r["baseline"]["recorded_calls"], 8)

        def success(**kw):
            http.request_json("https://example.test/api", "mock")
            return {"status": "ok", "api_calls": 3, "folder_cache_hit": True}

        resp = MagicMock()
        resp.__enter__.return_value.status = 200
        with (
            patch("urllib.request.urlopen", side_effect=[TimeoutError(), resp]),
            patch("time.sleep"),
        ):
            self.assertEqual(self.tick(success)["api_attempts"], 2)
        self.tick(lambda **kw: dict(status="skipped_quiet", api_calls=0))
        self.tick(lambda **kw: dict(status="paused_2fa"))
        self.tick(lambda **kw: dict(status="skipped_quiet", api_calls=0), 3600)
        r = usage.report(self.db, 7, now=self.now + 4000)
        self.assertEqual(r["measured"]["api_attempts"], 2)
        self.assertEqual(r["measured"]["quiet_skip_attempts"], 0)
        self.assertEqual(r["estimate"]["eligible_ticks"], 3)
        self.assertEqual(r["estimate"]["matched_ticks"], 2)
        self.assertEqual(r["estimate"]["saved_calls"], 13)
        self.assertEqual(r["estimate"]["saved_pct"], 81.25)
        self.assertEqual(sum(day["issues"] for day in r["daily_local"].values()), 1)

    def test_error_still_counts_attempts(self):
        def fail(**kw):
            http.request_json("https://example.test/api", "mock")

        with (
            patch("urllib.request.urlopen", side_effect=TimeoutError()),
            patch("time.sleep"),
        ):
            with self.assertRaises(config.CliError):
                self.tick(fail)
        r = usage.report(self.db, 1, now=self.now)
        self.assertEqual(r["measured"]["api_attempts"], 3)
        self.assertEqual(r["measured"]["statuses"], {"error": 1})
        self.assertIsNone(r["estimate"]["saved_calls"])
        self.assertEqual(
            usage.report(self.db, 1, now=self.now + 90000)["measured"]["ticks"], 0
        )

    def test_launchd_meter_skips_without_login(self):
        base = os.path.dirname(self.db)
        plist = os.path.join(base, "job.plist")
        with (
            patch.object(sink, "LAUNCHD_PLIST", plist),
            patch.object(sink, "LAUNCHD_LOG", os.path.join(base, "log")),
            patch.object(sink.subprocess, "run", return_value=MagicMock(returncode=0)),
        ):
            sink.sink_schedule("install", adaptive=True)
        env = plistlib.loads(Path(plist).read_bytes())["EnvironmentVariables"]
        self.assertTrue(env[usage.ENV].isdigit())
        con = sink.open_sink_db(self.db)
        con.execute(
            "INSERT INTO sync_runs(started_at,mode,status) VALUES (?,'scheduled','ok')",
            (sink._now_iso(),),
        )
        con.commit()
        con.close()
        from mo365_teams import cli

        with (
            patch.dict(os.environ, env),
            patch.object(sink, "SINK_DB_PATH", self.db),
            patch.object(sink, "SINK_LOCK_PATH", os.path.join(base, "lock")),
            patch.object(
                sink.auth, "load_accounts", side_effect=AssertionError("auth")
            ),
            patch("sys.stdout"),
        ):
            for extra in (["--dry-run"], []):
                with self.assertRaises(SystemExit):
                    cli.main(["sink", "sync", "--scheduled", "--adaptive", *extra])
        r = usage.report(self.db)
        self.assertEqual(r["measured"]["statuses"], {"skipped_quiet": 1})
        self.assertEqual(r["measured"]["api_attempts"], 0)
