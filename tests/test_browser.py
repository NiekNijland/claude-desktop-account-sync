import contextlib
import importlib.machinery
import importlib.util
import io
import os
import sqlite3
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

path = str(Path(__file__).resolve().parent.parent / "claude-account-sync")
loader = importlib.machinery.SourceFileLoader("claude_account_sync_browser", path)
spec = importlib.util.spec_from_loader("claude_account_sync_browser", loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)

SCHEMA = """
CREATE TABLE meta(key LONGVARCHAR NOT NULL UNIQUE PRIMARY KEY, value LONGVARCHAR);
CREATE TABLE cookies(creation_utc INTEGER NOT NULL,host_key TEXT NOT NULL,top_frame_site_key TEXT NOT NULL,
  name TEXT NOT NULL,value TEXT NOT NULL,encrypted_value BLOB NOT NULL,path TEXT NOT NULL,expires_utc INTEGER NOT NULL,
  is_secure INTEGER NOT NULL,is_httponly INTEGER NOT NULL,last_access_utc INTEGER NOT NULL,has_expires INTEGER NOT NULL,
  is_persistent INTEGER NOT NULL,priority INTEGER NOT NULL,samesite INTEGER NOT NULL,source_scheme INTEGER NOT NULL,
  source_port INTEGER NOT NULL,last_update_utc INTEGER NOT NULL,source_type INTEGER NOT NULL,
  has_cross_site_ancestor INTEGER NOT NULL);
CREATE UNIQUE INDEX cookies_unique_index ON cookies(host_key, top_frame_site_key, has_cross_site_ancestor, name,
  path, source_scheme, source_port);
"""
FUTURE = mod.chrome_now() + 10**13
SITES = [f"site{i}.example" for i in range(10)]


class BrowserTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = Path(self.tmp.name) / "Application Support" / "Claude"
        self.jar = self.app / mod.BROWSER_JAR / "Cookies"
        self.jar.parent.mkdir(parents=True)
        self.store = self.app / mod.BROWSER_STORE
        self.make_jar(self.jar)
        self.running = False
        self.notes = []
        for redirect in (contextlib.redirect_stdout, contextlib.redirect_stderr):
            cm = redirect(io.StringIO())
            cm.__enter__()
            self.addCleanup(cm.__exit__, None, None, None)

    def make_jar(self, path, version="24"):
        with contextlib.closing(sqlite3.connect(path)) as db, db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO meta VALUES ('version', ?)", (version,))

    def put(self, host, name="sid", value=b"enc", updated=1, expires=FUTURE, persistent=1, path=None, created=1):
        with contextlib.closing(sqlite3.connect(path or self.jar)) as db, db:
            db.execute("INSERT OR REPLACE INTO cookies VALUES (?, ?, '', ?, '', ?, '/', ?, 1, 1, 1, 1, ?, 1, 0, 2, 443, ?, 0, 0)",
                       (created, host, name, value, expires, persistent, updated))
        bump(path or self.jar)

    def clear(self):
        with contextlib.closing(sqlite3.connect(self.jar)) as db, db:
            db.execute("DELETE FROM cookies")
        bump(self.jar)

    def cookies(self, path=None):
        with contextlib.closing(sqlite3.connect(path or self.jar)) as db:
            return {(h, n): (v, u) for h, n, v, u in
                    db.execute("SELECT host_key, name, encrypted_value, last_update_utc FROM cookies")}

    def browser(self, dry_run=False):
        return mod.BrowserSync(self.app, dry_run=dry_run, running=lambda: self.running,
                               notify=self.notes.append, wait=0)

    def fill_and_snapshot(self):
        for site in SITES:
            self.put(f".{site}")
        self.put(".claude.ai", "sessionKey")
        self.browser().turn_on()

    def test_nothing_happens_while_browser_sync_is_off(self):
        self.put(".site.example")
        self.browser().run()
        self.assertFalse(self.store.exists())

    def test_turn_on_keeps_a_private_snapshot(self):
        self.fill_and_snapshot()
        self.assertEqual(stat.S_IMODE(self.store.stat().st_mode), 0o700)
        snapshot = self.store / "Cookies"
        self.assertEqual(stat.S_IMODE(snapshot.stat().st_mode), 0o600)
        self.assertEqual(self.cookies(snapshot), self.cookies())

    def test_snapshot_follows_normal_changes_and_a_logout_stays_a_logout(self):
        self.fill_and_snapshot()
        with contextlib.closing(sqlite3.connect(self.jar)) as db, db:
            db.execute("DELETE FROM cookies WHERE host_key = '.site0.example'")
        self.put(".new.example")
        bump(self.jar)
        self.running = False
        self.browser().run()
        snapshot = self.cookies(self.store / "Cookies")
        self.assertNotIn((".site0.example", "sid"), snapshot)
        self.assertIn((".new.example", "sid"), snapshot)
        self.assertNotIn((".site0.example", "sid"), self.cookies())
        self.assertEqual(self.notes, [])

    def test_wipe_while_app_runs_waits_and_notifies_once(self):
        self.fill_and_snapshot()
        self.clear()
        self.put(".site0.example", value=b"relogin", updated=5)
        self.running = True
        self.browser().run()
        self.browser().run()
        self.assertEqual(len(self.notes), 1)
        self.assertTrue((self.store / "pending").exists())
        self.assertEqual(len(self.cookies()), 1)
        self.assertEqual(len(self.cookies(self.store / "Cookies")), len(SITES) + 1)

    def test_wipe_is_merged_back_once_the_app_has_quit(self):
        self.fill_and_snapshot()
        self.put(".old.example", "gone", expires=1, path=self.store / "Cookies")
        self.put(".session.example", "tmp", persistent=0, path=self.store / "Cookies")
        self.clear()
        self.put(".site0.example", value=b"relogin", updated=5)
        self.running = True
        self.browser().run()
        self.running = False
        self.browser().run()
        jar = self.cookies()
        self.assertEqual(jar[(".site0.example", "sid")], (b"relogin", 5))
        self.assertEqual(set(jar), {(f".{s}", "sid") for s in SITES})
        self.assertFalse((self.store / "pending").exists())
        self.assertEqual(len(self.cookies(self.store / "Cookies.before-restore")), 1)

    def test_a_newer_snapshot_cookie_replaces_an_older_one(self):
        self.fill_and_snapshot()
        self.put(".site1.example", value=b"fresh", updated=9, path=self.store / "Cookies")
        self.clear()
        self.put(".site1.example", value=b"stale", updated=2)
        self.browser().run()
        self.assertEqual(self.cookies()[(".site1.example", "sid")], (b"fresh", 9))

    def test_a_changed_database_format_is_not_merged(self):
        self.fill_and_snapshot()
        self.jar.unlink()
        self.make_jar(self.jar, version="25")
        self.browser().run()
        self.assertEqual(self.cookies(), {})
        self.assertFalse((self.store / "pending").exists())
        self.assertFalse((self.store / "Cookies").exists())

    def test_dry_run_changes_nothing(self):
        self.fill_and_snapshot()
        self.clear()
        self.browser(dry_run=True).run()
        self.assertEqual(self.cookies(), {})
        self.assertFalse((self.store / "pending").exists())
        self.assertEqual(self.notes, [])

    def test_turn_off_deletes_the_snapshots(self):
        self.fill_and_snapshot()
        self.browser().turn_off()
        self.assertFalse(self.store.exists())

    def test_syncer_runs_browser_sync(self):
        root = self.app / "claude-code-sessions"
        root.mkdir()
        self.store.mkdir()
        self.put(".site.example")
        mod.Syncer(root).run()
        self.assertTrue((self.store / "Cookies").exists())

    def test_cookies_sites_set_again_after_a_wipe_do_not_hide_it(self):
        for site in SITES[:4]:
            for name in ("sid", "_ga", "consent"):
                self.put(f".{site}", name)
        self.browser().turn_on()
        self.clear()
        for site in SITES[:4]:
            self.put(f".{site}", "_ga", created=99)
        self.running = True
        self.browser().run()
        self.assertEqual(len(self.notes), 1)
        self.assertEqual(len(self.cookies(self.store / "Cookies")), 12)

    def test_logging_out_of_the_biggest_site_is_not_a_wipe(self):
        for i in range(6):
            self.put(".github.com", f"c{i}")
        self.put(".one.example")
        self.put(".two.example")
        self.browser().turn_on()
        with contextlib.closing(sqlite3.connect(self.jar)) as db, db:
            db.execute("DELETE FROM cookies WHERE host_key = '.github.com'")
        bump(self.jar)
        self.browser().run()
        self.assertEqual(self.notes, [])
        self.assertFalse((self.store / "pending").exists())
        self.assertEqual(len(self.cookies(self.store / "Cookies")), 2)

    def test_a_wipe_right_after_a_night_asleep_is_still_caught(self):
        self.fill_and_snapshot()
        hours_ago = time.time() - 8 * 3600
        os.utime(self.store / "checked", (hours_ago, hours_ago))
        self.clear()
        self.running = True
        self.browser().run()
        self.assertEqual(len(self.notes), 1)

    def test_a_missing_snapshot_does_not_leave_a_restore_stuck(self):
        self.fill_and_snapshot()
        self.clear()
        self.running = True
        self.browser().run()
        (self.store / "Cookies").unlink()
        self.browser().run()
        self.assertFalse((self.store / "pending").exists())
        self.assertTrue((self.store / "Cookies").exists())

    def test_an_unreadable_snapshot_is_dropped_not_retried_forever(self):
        self.fill_and_snapshot()
        self.clear()
        self.running = True
        self.browser().run()
        (self.store / "Cookies").write_bytes(b"not a database")
        self.running = False
        self.browser().run()
        self.assertFalse((self.store / "pending").exists())

    def test_an_old_snapshot_is_replaced_not_restored(self):
        self.fill_and_snapshot()
        os.utime(self.store / "checked", (1000, 1000))
        self.clear()
        self.browser().run()
        self.assertEqual(self.notes, [])
        self.assertEqual(self.cookies(self.store / "Cookies"), {})

    def test_a_locked_jar_keeps_the_snapshot_for_the_next_round(self):
        self.fill_and_snapshot()
        self.clear()
        blocker = sqlite3.connect(self.jar, isolation_level=None)
        self.addCleanup(blocker.close)
        blocker.execute("BEGIN IMMEDIATE")
        with mock.patch.object(mod, "SQLITE_TIMEOUT", 0.1):
            self.browser().run()
        self.assertTrue((self.store / "pending").exists())
        self.assertEqual(len(self.cookies(self.store / "Cookies")), len(SITES) + 1)
        blocker.execute("ROLLBACK")
        self.browser().run()
        self.assertFalse((self.store / "pending").exists())
        self.assertEqual(len(self.cookies()), len(SITES))

    def test_turn_on_during_a_pending_restore_keeps_the_snapshot(self):
        self.fill_and_snapshot()
        self.clear()
        self.running = True
        self.browser().run()
        self.browser().turn_on()
        self.assertEqual(len(self.cookies(self.store / "Cookies")), len(SITES) + 1)

    def test_the_agent_skips_a_round_while_another_holds_the_browser_lock(self):
        self.fill_and_snapshot()
        self.clear()
        with open(self.browser().lock_path, "w") as lock:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.browser().run()
        self.assertEqual(self.notes, [])

    def test_check_does_not_count_browser_work_as_files(self):
        root = self.app / "claude-code-sessions"
        for account in ("a", "b"):
            (root / account / "org").mkdir(parents=True)
        self.fill_and_snapshot()
        self.clear()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            mod.check(root)
        self.assertIn("A sync would change 0 files", out.getvalue())
        self.assertIn("Browser sync is on", out.getvalue())

    def test_app_running_sees_the_app_and_its_helpers_only(self):
        def ps(text):
            return mock.patch.object(mod.subprocess, "run", return_value=mock.Mock(stdout=text))
        with ps("/Applications/Claude.app/Contents/MacOS/Claude\n"):
            self.assertTrue(mod.app_running())
        with ps("/Applications/Claude.app/Contents/Frameworks/Claude Helper.app/Contents/MacOS/Claude Helper\n"):
            self.assertTrue(mod.app_running())
        with ps("/Applications/Claude.app/Contents/Helpers/disclaimer\n/x/claude.app/Contents/MacOS/claude\n"):
            self.assertFalse(mod.app_running())

    def test_own_hosts(self):
        self.assertTrue(mod.own_host(".claude.ai"))
        self.assertTrue(mod.own_host("api.anthropic.com"))
        self.assertFalse(mod.own_host(".notclaude.ai"))


def bump(path):
    later = time.time() + 1
    os.utime(path, (later, later))


if __name__ == "__main__":
    unittest.main()
