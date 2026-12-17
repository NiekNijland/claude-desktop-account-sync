# claude-desktop-account-sync

[![Tests](https://github.com/NiekNijland/claude-desktop-account-sync/actions/workflows/test.yml/badge.svg)](https://github.com/NiekNijland/claude-desktop-account-sync/actions/workflows/test.yml)

Keep the Claude desktop app's **Code sessions** (and optionally **scheduled tasks** and **built-in browser logins**) in step between several accounts on one Mac.

The desktop app stores the sidebar list per account, so a session started under account A is missing under account B, even though the transcripts in `~/.claude/projects` are shared. Scheduled tasks have the same problem: the task files are shared, but each account has its own list of schedules.

This script syncs the per-account metadata in the background. One Python file, no dependencies, macOS only.

> **Unofficial.** It reads and writes the app's undocumented files and may break after an app update. You don't need to quit the app, but keep a copy of `~/Library/Application Support/Claude/claude-code-sessions` before the first run.

## How it works

For every organisation that more than one account belongs to, the folders `claude-code-sessions/<account>/<org>/` are synced with each other. Accounts in different organisations are not synced, and with one account nothing happens.

- Session metadata (`local_*.json`): the newest file wins and is copied to the others when its content differs. A file that is not valid JSON is never copied.
- Deleted sessions (`deleted_*` markers) are propagated; the metadata they remove goes to `claude-code-sessions-sync-trash/`.
- With `--schedules`: `scheduled-tasks.json`, newest file wins. An empty or unreadable list never overwrites a populated one.
- With `--union`: scheduled tasks are merged by id instead (the most recent `lastRunAt` wins per task; ties go to the newest file). Use it once to combine lists that have drifted apart. A task deleted on one side comes back, so do not leave it on.
- A deleted session and an overwritten `scheduled-tasks.json` are first copied to the trash folder, and kept for 30 days. Routine session updates are not backed up.
- A session file, or any `scheduled-tasks.json` of the group, modified in the last 2 seconds makes that round skip it, so a half-written file is not copied around.

Symlinking the folders together does not work: the app fails with `ENOTDIR` and keeps sessions only in memory.

## Browser logins

The app's built-in browser keeps one cookie jar for all accounts, and the app clears it on purpose whenever the signed-in account changes: after signing out and in, and also through the app's own account switcher. Afterwards the app offers to import cookies from Chrome again, which only helps if Chrome is up to date.

With browser sync on, the tool keeps a snapshot of the jar and merges it back:

- When the jar has changed, the agent copies `Partitions/launch-preview-cowork-shared/Cookies` to `claude-account-sync-browser/Cookies` (folder `700`, file `600`, next to the session folder). It uses SQLite's backup API, so the copy is consistent while the app runs.
- It counts a wipe when fewer than 30% of the sites in the snapshot (at least 3) still have any of their cookies. A cookie only counts as still there when its creation time matches, so cookies that sites set again after the sign-out don't hide a wipe. Logging out of one site is not a wipe.
- On a wipe it shows a notification, logs it, and stops updating the snapshot.
- The app only reads the jar at startup, so the snapshot goes back in while the app is closed. You don't have to do anything: the agent restarts Claude by itself (quit, merge, open again, a few seconds) and shows a notification when it does.
- **Right after you sign in again** (between 15 seconds and 5 minutes after), it restarts as soon as you pause typing and clicking for 20 seconds. An account switch already stops every Code session at sign-in, so the restart interrupts nothing that was running before. It does wait for a prompt you sent after signing in (from the moment you send it) until that turn ends. In practice the logins are back within about a minute of signing in. If you resume several sessions straight away, the window may pass, and the rules below apply.
- **Later**, for example when the 5 minutes have passed, it restarts once all of these hold:
  - no Code session has a turn running;
  - no Code session file changed in the last 3 minutes;
  - you have not touched the keyboard or mouse for 2 minutes.
- It reads sign-ins and turns from the app's own log (`~/Library/Logs/Claude/main.log` and as many rotated `mainN.log` files as needed). If the log shows no Code turns at all (an app update may have reworded it), it does not restart. A turn that has looked open for more than 2 hours counts as finished. Work that keeps going after a turn ends (background shells or subagents), Cowork sessions and a chat answer streaming on claude.ai are not seen and stop with the restart.
- It restarts at most once every 10 minutes and at most 3 times per wipe, then falls back to a notification asking you to quit and reopen Claude. Only the launch agent (`--agent`, set by the Homebrew service and by `install`) restarts Claude, never a command you run. While a restore waits, the log says why each time the reason changes, and `check` shows it. If Claude was quit by the agent but could not be opened again, a later round opens it.
- The quit is a normal quit signal (SIGTERM, the same cleanup as ⌘Q), so macOS asks for no Automation permission. If you quit Claude yourself while a restore is waiting, the agent merges as soon as it sees that (it watches 45 seconds of every minute) and leaves Claude closed, unless the agent itself tried to quit Claude in the 10 minutes before. Cookies you set after the switch win over older ones from the snapshot.
- Only persistent, unexpired cookies are restored, and never those for `claude.ai`, `claude.com` or `anthropic.com`. The jar as it was before the merge is kept as `Cookies.before-restore`, and the snapshot that was merged as `Cookies.restored` (until the next restore). After a restore a notification says the logins are back. Don't use the app's "Import from Chrome" then: it replaces the restored cookies with Chrome's, which are older if you rarely use Chrome. If anything goes wrong that is not the snapshot's own fault (a locked jar, a full disk), the merge is tried again next round. Only an unreadable snapshot or a changed cookie format ends the restore, and even then the snapshot is kept as `Cookies.bad`.
- Cookies stay encrypted with the app's own Keychain key (`Claude Safe Storage`, the same for every account). The tool never decrypts them.
- If the agent has not run for a week (stopped, uninstalled), the next round takes a fresh snapshot instead of comparing against the old one, so old logouts are not undone.

```bash
claude-account-sync browser-on    # take the first snapshot; the agent keeps it current
claude-account-sync browser-off   # stop, and delete the snapshots
```

If you clear the browser's data on purpose, a quit brings it back. Run `browser-off` first (and `browser-on` again afterwards). Logins that live in a site's localStorage instead of cookies are not covered. `uninstall` and `brew uninstall` leave the snapshots, so run `browser-off` first.

The app clears the jar on an account change on purpose, so one account doesn't see another's logins. Browser sync undoes that for every account on this Mac, also across organisations: your work account's browser pane gets your personal logins, and the other way round. Only turn it on if that is what you want.

## Install

**With Homebrew** (recommended):

```bash
brew install NiekNijland/tap/claude-account-sync
claude-account-sync check            # shows your accounts and what would change
claude-account-sync --union        # only if check says the scheduled tasks differ
brew services start claude-account-sync
```

`brew services` runs the sync every minute, including scheduled tasks (newest list wins, so merge differing lists once with `--union` first). Update with `brew upgrade`, remove with `brew services stop claude-account-sync && brew uninstall claude-account-sync`.

**Without Homebrew:**

```bash
git clone https://github.com/NiekNijland/claude-desktop-account-sync.git
cd claude-desktop-account-sync
./claude-account-sync install
```

`install` is guided: it shows your accounts and what would change, offers to keep scheduled tasks in sync, offers to merge task lists that differ (nothing is lost), offers browser sync (off unless you say yes, also with `--yes`), and asks before it installs the launch agent. `--yes` accepts all defaults. The agent runs every minute; new accounts are picked up automatically. After `git pull`, run `install` again to update the installed copy.

Sign in with both accounts in the Claude desktop app, and open the Code tab once with each, before you install.

Log: `~/Library/Logs/claude-account-sync.log`, one timestamped summary line per round that changed something (`-v` lists every file). Past 1 MB it moves to `claude-account-sync.log.1`. After updating from a version before 0.4.0 without Homebrew, run `install` again so the agent gets `--agent`. `./claude-account-sync uninstall` removes the agent and the installed script; the log, the trash folder and the lock file (`.claude-account-sync.lock`, next to the session folder) stay.

## Usage

`claude-account-sync [sync|check|install|uninstall|browser-on|browser-off] [options]`; `sync` is the default. `check` only describes your accounts and what a sync would change. Browser sync runs as part of `sync` once `browser-on` has created its folder.

| Flag | Effect |
| --- | --- |
| `-n`, `--dry-run` | Print what would change, change nothing, not even a lock file (also for `install` and `uninstall`) |
| `-v`, `--verbose` | Also say when there is nothing to sync |
| `--schedules` | Also sync `scheduled-tasks.json` |
| `--union` | One-off merge of scheduled tasks by id (implies `--schedules`, `sync` only) |
| `--agent` | Set by the launch agent: wait for Claude to quit and restart it for browser sync |
| `--yes` | `install`: accept the defaults without asking |
| `--version` | Print the version |
| `--root PATH` | Session folder, or set `CLAUDE_SESSIONS_ROOT` |

## Caveats

- The agent and the running app can touch the same file. The 2-second rule and the trash folder limit the damage, but there is no real coordination.
- The app may only read `scheduled-tasks.json` at startup, so a task made on one account can show up on the other after an app restart.
- A scheduled task created on both accounts at the same moment loses one of them (newest file wins).
- Deleting your last scheduled task on one account is undone by the next sync, because an empty list never overwrites a populated one.
- A deleted session id stays deleted: if a session with that id turns up again, it is moved to the trash.
- Browser sync depends on the app's cookie format, on where it keeps the jar, and on the wording of two lines in the app's log. If the format version changes, the tool skips the merge and starts a fresh snapshot.
- Without Homebrew, the launch agent starts the script through its `env python3` shebang with `PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin`, so any Python 3.9+ on those paths works. The Homebrew formula pins its own Python instead.

## Tests

```bash
python3 -m unittest discover -s tests
```

## License

MIT
