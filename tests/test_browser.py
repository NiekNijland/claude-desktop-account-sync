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

    def restarter(self, ready=True):
        calls = []

        def quit_app():
            calls.append("quit")
            self.running = False

        def open_app():
            calls.append("open")
            self.running = True
            return True

        browser = mod.BrowserSync(self.app, running=lambda: self.running, notify=self.notes.append, wait=0,
                                  auto_restart=True, blocker=lambda: None if ready else "a Code turn is running",
                                  quit_app=quit_app, open_app=open_app)
        return browser, calls

    def wipe_while_running(self):
        self.fill_and_snapshot()
        self.clear()
        self.running = True

    def test_claude_restarts_by_itself_and_gets_the_logins_back(self):
        self.wipe_while_running()
        browser, calls = self.restarter()
        browser.run()
        self.assertEqual(calls, ["quit", "open"])
        self.assertEqual(len(self.cookies()), len(SITES))
        self.assertFalse((self.store / "pending").exists())
        self.assertIn("No need to import them from Chrome", self.notes[-1])
        kept = self.store / "Cookies.restored"
        self.assertEqual(len(self.cookies(kept)), len(self.cookies(self.store / "Cookies")))
        self.assertEqual(kept.stat().st_mode & 0o777, 0o600)

    def test_no_restart_while_signed_out_or_a_session_is_busy(self):
        self.wipe_while_running()
        browser, calls = self.restarter(ready=False)
        browser.run()
        self.assertEqual(calls, [])
        self.assertTrue((self.store / "pending").exists())

    def test_only_the_agent_restarts_claude(self):
        self.wipe_while_running()
        browser, calls = self.restarter()
        browser.auto_restart = False
        browser.run()
        self.assertEqual(calls, [])

    def test_no_second_restart_within_ten_minutes(self):
        self.wipe_while_running()
        browser, calls = self.restarter()
        browser.run()
        (self.store / "last-restart").touch()
        (self.store / "pending").touch()
        self.running = True
        browser.run()
        self.assertEqual(calls, ["quit", "open"])

    def test_a_slow_quit_is_finished_by_a_later_round(self):
        self.wipe_while_running()
        browser, calls = self.restarter()
        browser.quit_app = lambda: calls.append("quit")
        with mock.patch.object(mod, "QUIT_TIMEOUT", 0):
            browser.run()
        self.assertEqual(calls, ["quit"])
        self.assertTrue((self.store / "pending").exists())
        self.assertEqual(self.cookies(), {})
        self.running = False
        browser.run()
        self.assertEqual(calls, ["quit", "open"])
        self.assertEqual(len(self.cookies()), len(SITES))
        self.assertFalse((self.store / "reopen").exists())

    def test_a_failed_open_is_tried_again(self):
        self.wipe_while_running()
        browser, calls = self.restarter()
        good_open = browser.open_app
        browser.open_app = lambda: calls.append("open-failed") or False
        browser.run()
        self.assertTrue((self.store / "reopen").exists())
        browser.open_app = good_open
        browser.run()
        self.assertEqual(calls, ["quit", "open-failed", "open"])
        self.assertFalse((self.store / "reopen").exists())

    def test_a_user_quit_is_not_followed_by_an_open(self):
        self.wipe_while_running()
        browser, calls = self.restarter(ready=False)
        browser.run()
        self.running = False
        browser.run()
        self.assertEqual(calls, [])
        self.assertEqual(len(self.cookies()), len(SITES))

    def test_restarts_stop_after_three_attempts(self):
        self.wipe_while_running()
        browser, calls = self.restarter()
        browser.quit_app = lambda: calls.append("quit")
        (self.store / "pending").touch()
        with mock.patch.object(mod, "QUIT_TIMEOUT", 0), mock.patch.object(mod, "RESTART_EVERY_SECONDS", 0):
            for _ in range(5):
                browser.run()
        self.assertEqual(calls.count("quit"), 3)

    def test_claude_is_opened_again_even_if_the_merge_fails(self):
        self.wipe_while_running()
        browser, calls = self.restarter()
        blocker = sqlite3.connect(self.jar, isolation_level=None)
        self.addCleanup(blocker.close)
        blocker.execute("BEGIN IMMEDIATE")
        with mock.patch.object(mod, "SQLITE_TIMEOUT", 0.1):
            browser.run()
        self.assertEqual(calls, ["quit", "open"])
        self.assertTrue((self.store / "pending").exists())

    def test_app_state_reads_sign_in_and_open_turns_from_the_app_log(self):
        now = time.mktime(time.strptime("2026-12-08 22:10:00", "%Y-%m-%d %H:%M:%S"))
        log = [
            "2026-12-08 20:00:00 [info] Mapping internal session local_old to CLI session x",
            "2026-12-08 22:05:27 [info] [account] Login-state transition (loggedOut: false → true, uuid: a → <none>), clearing",
            "2026-12-08 22:06:00 [info] Mapping internal session local_a to CLI session y",
            "2026-12-08 22:07:00 [info] [Stop hook] Query completed for session local_a",
        ]
        self.assertEqual(mod.app_state(log, now), (False, now - mod.log_time(log[1]), False, True, False))
        log.append("2026-12-08 22:08:00 [info] [account] Login-state transition (loggedOut: true → false, uuid: <none> → b), clearing")
        self.assertEqual(mod.app_state(log, now)[:2], (True, 120))
        log.append("2026-12-08 22:09:00 [info] Mapping internal session local_a to CLI session y")
        self.assertTrue(mod.app_state(log, now)[2])
        self.assertEqual(mod.app_state([], now), (None, None, False, False, False))
        log.append("2026-12-08 22:09:30 [info] Session local_a query iterator completed")
        self.assertFalse(mod.app_state(log, now)[2])

    def app_log(self, *lines, name="main.log"):
        logs = self.app / "logs"
        logs.mkdir(exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 600))
        (logs / name).write_text("".join(f"{stamp} [info] {line}\n" for line in lines), encoding="utf-8")
        return logs

    def blocker(self, logs, idle=300):
        sessions = self.app / "claude-code-sessions"
        return mod.restart_blocker(logs, sessions_root=sessions, idle=lambda: idle)

    SIGNED_IN = "[account] Login-state transition (loggedOut: true → false, uuid: a → b)"
    TURN_DONE = ("Mapping internal session local_z to CLI session q", "[Stop hook] Query completed for session local_z")

    def test_restart_needs_a_settled_sign_in_no_open_turn_and_an_idle_user(self):
        logs = self.app_log(self.SIGNED_IN, *self.TURN_DONE)
        self.assertIsNone(self.blocker(logs))
        self.assertEqual(self.blocker(logs, idle=30), "you are using the Mac")
        logs = self.app_log(self.SIGNED_IN, *self.TURN_DONE, "Mapping internal session local_z to CLI session q")
        self.assertEqual(self.blocker(logs), "a Code turn is running")
        self.assertEqual(self.blocker(self.app / "nowhere"), "you are signed out")

    def test_restart_fails_closed_when_the_log_shows_no_turns(self):
        logs = self.app_log(self.SIGNED_IN)
        self.assertIn("no Code turns", self.blocker(logs))
        logs = self.app_log(self.SIGNED_IN, self.TURN_DONE[1])
        self.assertIn("no Code turns", self.blocker(logs), "a reworded open line must not pass")

    def switch_log(self, *after, signed_in_ago=30):
        logs = self.app / "logs"
        logs.mkdir(exist_ok=True)
        stamp = lambda ago: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - ago))
        lines = [f"{stamp(900)} [info] Mapping internal session local_old to CLI session q",
                 f"{stamp(signed_in_ago)} [info] {self.SIGNED_IN}"]
        lines += [f"{stamp(5)} [info] {line}" for line in after]
        (logs / "main.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return logs

    def test_right_after_a_switch_claude_restarts_while_you_work(self):
        session = self.app / "claude-code-sessions" / "acct" / "org" / "local_1.json"
        session.parent.mkdir(parents=True)
        session.write_text("{}")
        logs = self.switch_log()
        self.assertIsNone(self.blocker(logs, idle=30), "the turn open before the switch was stopped by it")
        self.assertEqual(self.blocker(logs, idle=5), "you are typing or clicking")

    def test_a_turn_started_after_the_switch_holds_the_restart(self):
        held = "a Code turn started after the sign-in is running"
        logs = self.switch_log("Mapping internal session local_new to CLI session r")
        self.assertEqual(self.blocker(logs, idle=30), held)
        logs = self.switch_log("Mapping internal session local_new to CLI session r",
                               "[Stop hook] Query completed for session local_new")
        self.assertIsNone(self.blocker(logs, idle=30))
        logs = self.switch_log("Mapping internal session local_old to CLI session q")
        self.assertEqual(self.blocker(logs, idle=30), held, "a session resumed after the switch")

    def test_a_prompt_just_sent_holds_the_restart_before_its_turn_is_logged(self):
        logs = self.switch_log("LocalSessions.sendMessage: sessionId=local_new, messageLength=7, imageCount=0")
        self.assertEqual(self.blocker(logs, idle=30), "a Code turn started after the sign-in is running")
        logs = self.switch_log("Starting local session local_fresh in /tmp/x")
        self.assertEqual(self.blocker(logs, idle=30), "a Code turn started after the sign-in is running")

    def test_a_sent_prompt_without_a_turn_stops_counting_after_two_minutes(self):
        now = time.mktime(time.strptime("2026-12-08 23:00:00", "%Y-%m-%d %H:%M:%S"))
        log = ["2026-12-08 22:57:00 [info] LocalSessions.sendMessage: sessionId=local_x, messageLength=3"]
        self.assertFalse(mod.app_state(log, now)[2])
        self.assertTrue(mod.app_state(log, now - 120)[2])
        log = ["2026-12-08 22:50:00 [info] Mapping internal session local_x to CLI session y",
               "2026-12-08 22:51:00 [info] LocalSessions.sendMessage: sessionId=local_x, messageLength=3, priority=next"]
        self.assertTrue(mod.app_state(log, now)[2], "a message queued into a running turn keeps it open")

    def test_a_clock_set_back_counts_as_just_signed_in(self):
        logs = self.switch_log(signed_in_ago=-120)
        self.assertEqual(self.blocker(logs, idle=300), "you just signed in")

    def test_a_turn_opened_while_signed_out_does_not_hold_the_window(self):
        logs = self.app / "logs"
        logs.mkdir(exist_ok=True)
        stamp = lambda ago: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - ago))
        (logs / "main.log").write_text("\n".join([
            f"{stamp(60)} [info] [account] Login-state transition (loggedOut: false → true, uuid: a → <none>)",
            f"{stamp(50)} [info] Mapping internal session local_mid to CLI session q",
            f"{stamp(30)} [info] {self.SIGNED_IN}",
        ]) + "\n", encoding="utf-8")
        self.assertIsNone(self.blocker(logs, idle=30))

    def test_after_the_switch_window_the_quiet_rules_apply_again(self):
        logs = self.switch_log("Session local_old query iterator completed", *self.TURN_DONE,
                               signed_in_ago=mod.SWITCH_WINDOW_SECONDS + 60)
        self.assertEqual(self.blocker(logs, idle=0), "you are using the Mac")
        logs = self.switch_log(signed_in_ago=10)
        self.assertEqual(self.blocker(logs, idle=300), "you just signed in")

    def test_a_session_file_written_just_now_blocks_the_restart(self):
        logs = self.app_log(self.SIGNED_IN, *self.TURN_DONE)
        session = self.app / "claude-code-sessions" / "acct" / "org" / "local_1.json"
        session.parent.mkdir(parents=True)
        session.write_text("{}")
        self.assertIn("changed in the last few minutes", self.blocker(logs))
        old = time.time() - 600
        os.utime(session, (old, old))
        self.assertIsNone(self.blocker(logs))

    def test_the_sign_in_line_is_found_in_older_rotated_logs(self):
        self.app_log(self.SIGNED_IN, name="main3.log")
        for name in ("main2.log", "main1.log"):
            self.app_log("nothing to see", name=name)
        logs = self.app_log(*self.TURN_DONE)
        self.assertIsNone(self.blocker(logs))
        self.assertEqual(len(mod.app_log_lines(logs)), 5)

    def test_the_wait_reason_is_logged_once_and_shown_by_check(self):
        self.wipe_while_running()
        browser, calls = self.restarter(ready=False)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            browser.run()
            browser.run()
        self.assertEqual(out.getvalue().count("browser restore waits: a Code turn is running"), 1)
        self.assertIn("a restore is waiting (a Code turn is running)", browser.describe())
        browser.blocker = lambda: "you are using the Mac"
        with contextlib.redirect_stdout(out):
            browser.run()
        self.assertNotIn("using the Mac", out.getvalue(), "a quick change of reason is not logged again")
        self.assertIn("(you are using the Mac)", browser.describe())

    def test_a_broken_live_jar_keeps_the_snapshot_for_a_retry(self):
        self.wipe_while_running()
        self.browser().run()
        self.jar.write_bytes(b"not a database")
        self.running = False
        self.browser().run()
        self.assertTrue((self.store / "pending").exists())
        self.assertEqual(len(self.cookies(self.store / "Cookies")), len(SITES) + 1)

    def test_a_bad_snapshot_is_set_aside_not_deleted(self):
        self.wipe_while_running()
        self.browser().run()
        (self.store / "Cookies").write_bytes(b"not a database")
        self.running = False
        self.browser().run()
        self.assertFalse((self.store / "pending").exists())
        self.assertEqual((self.store / "Cookies.bad").read_bytes(), b"not a database")

    def test_dry_run_leaves_an_old_reopen_marker_alone(self):
        self.fill_and_snapshot()
        marker = self.store / "reopen"
        marker.touch()
        os.utime(marker, (1000, 1000))
        self.browser(dry_run=True).run()
        self.assertTrue(marker.exists())

    def test_logs_stop_at_main1_when_main_has_the_sign_in(self):
        logs = self.app / "logs"
        logs.mkdir()
        (logs / "main.log").write_text("2026-12-08 22:00:00 [info] [account] Login-state transition (loggedOut: true → false, uuid: a → b)\n",
                                       encoding="utf-8")
        for name in ("main1.log", "main2.log"):
            (logs / name).write_text(f"2026-12-08 21:00:00 [info] {name}\n", encoding="utf-8")
        self.assertEqual(len(mod.app_log_lines(logs)), 2)

    def test_a_third_timed_out_quit_notifies(self):
        self.wipe_while_running()
        browser, calls = self.restarter()
        browser.quit_app = lambda: calls.append("quit")
        (self.store / "restarts").write_text("2")
        with mock.patch.object(mod, "QUIT_TIMEOUT", 0):
            browser.run()
        self.assertEqual(len(self.notes), 3)
        self.assertIn("could not bring back", self.notes[-1])

    def test_a_turn_open_for_hours_counts_as_finished(self):
        now = time.mktime(time.strptime("2026-12-08 23:00:00", "%Y-%m-%d %H:%M:%S"))
        log = ["2026-12-08 20:00:00 [info] Mapping internal session local_x to CLI session y"]
        self.assertFalse(mod.app_state(log, now)[2])

    def test_main_pid_and_quit_cope_with_real_ps_output(self):
        ps = ("  4044 /Applications/Claude.app/Contents/Frameworks/Claude Helper (Renderer).app/Contents/MacOS/Claude Helper (Renderer)\n"
              "59765 /Applications/Claude.app/Contents/MacOS/Claude\n")
        with mock.patch.object(mod.subprocess, "run", return_value=mock.Mock(stdout=ps)):
            self.assertEqual(mod.app_main_pid(), 59765)
            with mock.patch.object(mod.os, "kill") as kill:
                mod.quit_app()
            kill.assert_called_once_with(59765, mod.signal.SIGTERM)
            with mock.patch.object(mod.os, "kill", side_effect=ProcessLookupError):
                mod.quit_app()

    def test_open_app_reports_failure(self):
        with mock.patch.object(mod.subprocess, "run", side_effect=mod.subprocess.TimeoutExpired("open", 30)):
            self.assertFalse(mod.open_app())
        with mock.patch.object(mod.subprocess, "run", return_value=mock.Mock(returncode=1, stderr="no")):
            self.assertFalse(mod.open_app())

    def test_own_hosts(self):
        self.assertTrue(mod.own_host(".claude.ai"))
        self.assertTrue(mod.own_host("api.anthropic.com"))
        self.assertFalse(mod.own_host(".notclaude.ai"))


def bump(path):
    later = time.time() + 1
    os.utime(path, (later, later))


if __name__ == "__main__":
    unittest.main()
