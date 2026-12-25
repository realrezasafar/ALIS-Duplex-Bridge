"""Offline tests for the one-command demo and read-only metadata report."""
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import bridge as b
import bridge_report as r


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        # Spaces, # and ? verify URI encoding, not just convenient paths.
        self.path = self.root / ("queue # %.sqlite" if os.name == "nt" else "queue # ?.sqlite")
        self.store = b.Store(self.path)
        self.t = 1000

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def submit(self, key, *, goal="test private goal", mode="mock", start="openai",
               now=None, limits=None):
        models = {"openai": "secret-model-id", "anthropic": "secret-peer-model-id"}
        return self.store.submit(goal, key, mode, start, models if mode == "api" else {},
                                 limits or b.Limits(), self.t if now is None else now)

    def snapshot(self, **kwargs):
        return r.read_snapshot(self.path, now=self.t + 100, **kwargs)

    def test_empty_snapshot(self):
        snap = self.snapshot()
        self.assertEqual(snap["totals"], {"jobs": 0, "turns": 0, "attempts": 0})
        self.assertEqual(snap["jobs"], [])
        self.assertIn("The queue is empty", r.render_snapshot(snap))

    def test_missing_db_refuses_creation(self):
        missing = self.root / "absent.sqlite"
        with self.assertRaises(FileNotFoundError):
            r.read_snapshot(missing)
        self.assertFalse(missing.exists())

    def test_wrong_existing_db_schema_fails(self):
        other = self.root / "other.sqlite"
        with sqlite3.connect(other):
            pass
        with self.assertRaises(sqlite3.OperationalError):
            r.read_snapshot(other)

    def test_expired_attempt_is_flagged_without_recovery(self):
        jid = self.submit("lease")
        self.store.claim(now=self.t)
        snap = self.snapshot()
        self.assertEqual(snap["expired"], 1)
        self.assertEqual(snap["counts"], {"running": 1})
        self.assertEqual(snap["jobs"][0]["attempts"][0]["state"], "inflight")
        page = r.render_snapshot(snap)
        self.assertIn("Human review needed", page)
        self.assertIn("lease expired", page)
        # Reporting must never run the mutable queue recovery.
        self.assertEqual(self.store.inspect(jid)["state"], "running")
        self.assertEqual(self.store.inspect(jid)["attempts"][0]["state"], "inflight")

    def test_recency_cap_does_not_change_total(self):
        self.submit("old", now=self.t)
        newest = self.submit("new", now=self.t + 1)
        snap = self.snapshot(max_jobs=1)
        self.assertEqual(snap["totals"]["jobs"], 2)
        self.assertEqual([job["id"] for job in snap["jobs"]], [newest])
        self.assertIn("Showing 1 newest of 2 jobs", r.render_snapshot(snap))

    def test_max_jobs_validated(self):
        for invalid in (0, 101, 2.3, True):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.snapshot(max_jobs=invalid)

    def test_modes_are_separate_and_metadata_excludes_sensitive_columns(self):
        self.submit("private-client-key", goal="DO_NOT_EXPORT_GOAL")
        b.step(self.store, now=self.t, runner=lambda _: b.Result(
            "DO_NOT_EXPORT_TEXT", "DO_NOT_EXPORT_PROVIDER_ID", 17, 9))
        api = self.submit("api-job", mode="api", now=self.t - 1)
        api_claim = self.store.claim(allow_api=True, now=self.t + 1)
        self.assertEqual(api_claim["job_id"], api)
        self.store.finish(api_claim, b.Result(
            "DO_NOT_EXPORT_API_TEXT", "DO_NOT_EXPORT_API_ID", 111, 222), now=self.t+2)
        snap = self.snapshot()
        self.assertEqual(snap["totals"]["attempts"], 2)
        self.assertEqual({p["mode"] for p in snap["providers"]}, {"mock", "api"})
        data = json.dumps(snap)
        page = r.render_snapshot(snap)
        for disallowed in ("DO_NOT_EXPORT_", "private-client-key", "secret-model-id",
                           "secret-peer-model-id", "request_sha256", "provider_id"):
            self.assertNotIn(disallowed, data)
            self.assertNotIn(disallowed, page)
        self.assertIn("not a bill", page)
        self.assertIn("synthetic", page)
        self.assertIn(">111<", page)
        self.assertIn(">222<", page)

    def test_unknown_attempt_counts_in_provider_and_warning(self):
        self.submit("uncertain")
        c = self.store.claim(now=self.t)
        self.store.finish(c, error=b.AdapterError("unknown", "private error: ignored"),
                          now=self.t+1)
        snap = self.snapshot()
        self.assertEqual(snap["counts"]["unknown"], 1)
        self.assertEqual(snap["providers"][0]["unknown"], 1)
        self.assertNotIn("private error", json.dumps(snap))
        self.assertIn("missing receipt", r.render_snapshot(snap))

    def test_special_id_escaped_and_nominal_labels_allowlisted(self):
        self.submit("escape")
        snap = self.snapshot()
        snap["jobs"][0]["id"] = '<script>alert("x")</script>'
        snap["jobs"][0]["state"] = 'unknown<script>'
        page = r.render_snapshot(snap)
        self.assertNotIn("<script>", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn("unrecognized", page)
        self.assertIn("default-src 'none'", page)

    def test_report_exclusive_creation_and_private_permission(self):
        out = self.root / "snapshot.html"
        r.write_report(self.path, out)
        self.assertTrue(out.is_file())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        original = out.read_bytes()
        with self.assertRaises(FileExistsError):
            r.write_report(self.path, out)
        self.assertEqual(out.read_bytes(), original)

    @unittest.skipUnless(hasattr(os, "symlink") and os.name != "nt", "Unix symlink test")
    def test_report_refuses_symlink_output(self):
        other = self.root / "private.txt"
        other.write_text("unchanged")
        dest = self.root / "report.html"
        dest.symlink_to(other)
        with self.assertRaises(FileExistsError):
            r.write_report(self.path, dest)
        self.assertEqual(other.read_text(), "unchanged")


class DemoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    @patch.object(b, "api_call", side_effect=AssertionError("Unexpected API call"))
    @patch.object(b, "post_json", side_effect=AssertionError("Unexpected network call"))
    @patch.dict(os.environ, {"OPENAI_API_KEY": "fake-key-not-for-use",
                             "ANTHROPIC_API_KEY": "fake-anthropic-not-for-use"})
    def test_demo_never_uses_api_even_if_keys_exist(self, http, api):
        dest = self.root / "demo"
        res = b.offline_demo(dest, turns=6, start="anthropic")
        self.assertEqual(res["mode"], "mock")
        self.assertEqual(res["api_calls"], 0)
        self.assertEqual(res["verified_peer_handoffs"], 5)
        self.assertEqual(res["provider_sequence"],
                         ["anthropic", "openai", "anthropic", "openai", "anthropic", "openai"])
        self.assertTrue((dest / "dashboard.html").is_file())
        self.assertTrue((dest / "demo.sqlite").is_file())
        self.assertNotIn("fake-key-not-for-use", (dest / "dashboard.html").read_text())
        api.assert_not_called()
        http.assert_not_called()

    def test_existing_demo_directory_preserved(self):
        dest = self.root / "demo"
        dest.mkdir()
        sentinel = dest / "keep.txt"
        sentinel.write_text("unchanged")
        with self.assertRaises(FileExistsError):
            b.offline_demo(dest)
        self.assertEqual(sentinel.read_text(), "unchanged")
        self.assertEqual(set(dest.iterdir()), {sentinel})

    def test_invalid_turns_does_not_create_directory(self):
        for n in (1, 13, True, 2.5):
            with self.subTest(n=n), self.assertRaises(ValueError):
                b.offline_demo(self.root/"invalid", turns=n)
        self.assertFalse((self.root/"invalid").exists())

    def test_cli_demo_report_and_missing_db(self):
        entry = str(Path(b.__file__).resolve())
        def run(*args):
            return subprocess.run([sys.executable, entry, *args], capture_output=True,
                                  text=True, cwd=self.root)
        demo = run("demo")
        self.assertEqual(demo.returncode, 0, demo.stderr)
        result = json.loads(demo.stdout)
        self.assertEqual(result["verified_peer_handoffs"], 3)
        report = run("--db", result["database"], "report", "--out", "manual.html")
        self.assertEqual(report.returncode, 0, report.stderr)
        page = (self.root/"manual.html").read_text()
        self.assertIn("Duplex Bridge / Queue snapshot", page)
        self.assertIn("Attempt timeline", page)
        self.assertNotIn("Compare ways to verify", page)
        self.assertNotIn("peer_digest", page)
        self.assertNotIn("<script", page)
        self.assertEqual(run("demo").returncode, 2)
        self.assertEqual(run("--db", "missing.sqlite", "report", "--out", "bad.html").returncode, 2)
        self.assertFalse((self.root/"missing.sqlite").exists())
        self.assertFalse((self.root/"bad.html").exists())
        self.assertFalse((self.root/"bridge.sqlite").exists())

    def test_cli_report_does_not_touch_default_database(self):
        dest = self.root/"new"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ret = b.main(["--db", str(self.root/"must-not-exist.sqlite"), "demo",
                          "--output-dir", str(dest)])
        self.assertEqual(ret, 0)
        self.assertFalse((self.root/"must-not-exist.sqlite").exists())


if __name__ == "__main__":
    unittest.main()
