# Local and remote server setup

## Which mode to choose

| Situation | Mode |
|-----------|------|
| Laptop / desktop you carry or use daily | **local** (default) — run `bunnify-server` on the same machine as Chrome and the CLI |
| Always-on home lab or shared household host | **remote** — one centralized server; other devices point at its URL |

On a laptop, prefer **local**. Chrome OpenSearch and the CLI both talk to the same base URL from `~/.config/bunnify/config.toml`. If that URL is a remote host and the host is unreachable, both the CLI and the browser fail — there is no automatic fallback to a local server. Re-run `bunnify setup` and choose local (or restore the remote) when that happens.

Remote mode fits a **home server** (or similar) that stays up on the LAN/VPN so phones, desktops, and laptops can share one bookmark install.

Switching from **local** to **remote** in `bunnify setup` stops the previous local server (and, on macOS, boots out an installed LaunchAgent) as soon as the new remote configuration is saved — whether the remote health check passed or you explicitly confirmed continuing with an unreachable URL — so a stale local process doesn't keep running and listening on its old port after the switch. If that stop fails, setup still saves the remote configuration and prints a warning with the exact `--pid-dir` command to stop it manually (`bunnify stop` itself refuses once `config.toml` records remote mode, which it already does by that point). Switching from **remote** to **local** has nothing to stop on the client side — it starts a fresh managed local server as usual.

## Setup

```bash
bunnify setup
# equivalent: bunnify --setup
```

In a development checkout, `./scripts/bunnify` and `./scripts/bunnify-server` prefer `uv run` when `uv` is on ``PATH``, otherwise they fall back to the checkout ``.venv`` (same entry points systemd uses).

Setup defaults to **local** mode when no preferences are saved yet. When `config.toml` already has a mode/URL, setup **shows that configuration** and asks `Keep this configuration? [Y/n]` first—Enter keeps it. Declining re-enters the prompts with the **previously configured mode** as the bracket default (not an unconditional `local`). `bunnify upgrade` and interactive `bunnify onboard` show the same summary and confirmation before changing server settings.

When `bookmarks.json` is missing, setup offers to install the example shortcuts (see [Configuration](CONFIG.md)). It then prompts for a free non-privileged listening port (default `8000`, or `0` for an OS-assigned port). If that port already serves a **different** Bunnify build, setup asks whether to stop it and start this CLI's build (even when the process was started with a different run directory). It then starts a managed server, verifies `/health`, and records the selected port in `config.toml` and under `$BUNNIFY_DATA_DIR/run/` (for example `~/scratch/bunnify/run` on service hosts). Remote mode prompts for a URL and saves it only after its `/health` response is HTTP 200 with body `ok`.

Verified settings are stored in `~/.config/bunnify/config.toml` (or `$XDG_CONFIG_HOME/bunnify/config.toml`):

```toml
mode = "local"
base_url = "http://127.0.0.1:8000"
local_port = 8000
```

`setup` is a reserved CLI shortcut name. Use `--base-url URL` for a one-time server override that is not persisted.

To stop the managed local server:

```bash
bunnify stop
# equivalent: bunnify --stop
```

That prints the URL and runtime directory, then stops the process recorded for this CLI install. Remote mode is unchanged — stop the host service there instead.

To check the currently configured mode, target URL, and reachability in one shot:

```bash
bunnify status
# equivalent: bunnify --status
```

On macOS, when the **server** LaunchAgent (`com.thehcma.bunnify`, installed by `bunnify setup`) is installed, `status` reports the same detail as `bunnify-server status` (loaded/healthy/binary/version) — not Spotty Bunny, which has its own `bunnify spotty-bunny status`. Otherwise it reports `mode`, `url`, `healthy`, and the running build for whichever managed local server or remote host is configured. Exit code `0` means the configured target is reachable and healthy; `1` means it is not (or Bunnify has never been configured — run `bunnify setup`).

### Switching between local and remote

Switching modes goes through `bunnify setup`'s verify-then-save flow: local mode's managed server must answer `/health` with `200 ok` before `config.toml` is updated, so a failed local switch leaves the previous, working configuration in place. Remote mode verifies `/health` too, but an unreachable URL only warns and asks `Continue with this URL anyway? [y/N]`; an explicit `y` saves it regardless — so an unreachable remote switch is not guaranteed to leave the prior configuration in place unless you decline that prompt. On macOS, `bunnify-server upgrade` (and `bunnify upgrade`'s server-agent refresh) follows the verify-before-replace rule for the server LaunchAgent itself — if the new build cannot be reloaded or does not become healthy, the previous LaunchAgent plist is restored and reloaded rather than left uninstalled; if that restore attempt also fails to become healthy, the restored plist is left on disk (unloaded) so a later `bunnify-server install` can retry it, rather than being deleted — the plist is only removed outright when there was no previous configuration to fall back to (a fresh install). Either way the failure is reported so you know local mode is down. Use `bunnify status` after any switch to confirm the configured target is healthy.

## Manual local workflow

```bash
mkdir -p ~/.local/share/bunnify/run
bunnify-server \
  --port 8000 \
  --pid-dir ~/.local/share/bunnify/run \
  --noninteractive

curl --max-time 2 http://127.0.0.1:8000/health

bunnify-server --stop --pid-dir ~/.local/share/bunnify/run
```

If port 8000 belongs to another service, use `--port 0`; the chosen port is written to `~/.local/share/bunnify/run/.bunnify.port`. Set `BUNNIFY_DATA_DIR` to relocate the SQLite database, logs, and managed runtime files together.

## Spotty Bunny (macOS)

PyObjC is installed automatically on macOS. Bare `spotty-bunny` still runs the overlay **in the foreground**. The login LaunchAgent is a distinct label from the server agent (`com.thehcma.bunnify`).

### Install

Requires [pipx](https://pipx.pypa.io/) on ``PATH`` (for example ``brew install pipx``). Then install bunnify and start the local server before the overlay agent:

```bash
# pipx
pipx install bunnify
bunnify setup                      # local server LaunchAgent + /health (interactive)
# or manual server (see Manual local workflow below)

spotty-bunny                     # foreground overlay
bunnify spotty-bunny             # same (reserved CLI token)
bunnify spotty-bunny install     # LaunchAgent (KeepAlive + RunAtLoad), and the Bunnify Links app
bunnify spotty-bunny status
bunnify spotty-bunny links status    # the Bunnify Links app that routes clicked links
bunnify spotty-bunny diagnostics     # the About panel's server and build facts as plain text, for a bug or an agent

# development checkout (the wrapper runs `uv run`)
./scripts/spotty-bunny
./scripts/spotty-bunny --verbose          # DEBUG: every tap event, chord, show/hide
./scripts/spotty-bunny --log-level INFO   # default; chord complete, show/hide, SIGINT
# same values as bunnify-server:
./scripts/spotty-bunny --log-level DEBUG
# rotating file (10 MiB × 5), same verbose format as bunnify-server:
# default ~/.local/share/bunnify/spotty-bunny.log
./scripts/spotty-bunny --log-file /tmp/spotty-bunny.log --verbose
```

`install` writes `~/Library/LaunchAgents/com.thehcma.bunnify.spotty-bunny.plist` from [`etc/launchd/com.thehcma.bunnify.spotty-bunny.plist.example`](https://github.com/the-hcma/bunnify/blob/main/etc/launchd/com.thehcma.bunnify.spotty-bunny.plist.example) with **ProgramArguments** set to the absolute path from `command -v spotty-bunny`, then `launchctl bootstrap "gui/$(id -u)"` that plist. It does **not** write the plist or bootstrap until **Accessibility** (called **Device Control and Data Access** on macOS 27+) and **Input Monitoring** are granted to the **Python interpreter behind the pipx/venv console script** (the venv ``python`` the wrapper ``exec``s), not only Terminal.app or iTerm. Grants are checked by running the interpreter as a short-lived launchd job, because a process started from your terminal inherits the terminal app's grants and would report them instead. Missing grants trigger the system prompts where the APIs allow it, then the checks run again. When run from an interactive terminal and a grant is still missing, the command walks you through each missing permission in turn: it says what to switch on (and the `Python.app` path to add if “Python” is not listed), offers to open that System Settings pane, waits for **Enter**, and re-checks before moving to the next one. If you answer no to “did the search box appear?”, it re-checks the grants and walks you through any that are missing before restarting the agent. Without a terminal, it prints System Settings → Privacy & Security instructions and exits non-zero.

After granting permissions, run `bunnify spotty-bunny install` again (or `bunnify spotty-bunny upgrade`) so launchd starts a fresh process with the new grants. A process that started before TCC was granted may not receive Control chord events until it is restarted.

Shortcuts that open in a specific Edge or Chrome profile need a third, optional grant: **Full Disk Access** for the same executable, so Spotty Bunny can read the browser's profile list. Add the interpreter path that `bunnify spotty-bunny status` prints (the real Python executable, not `Python.app`), restart with `bunnify spotty-bunny upgrade`, and see [Browser and profile](CONFIG.md#browser-and-profile) for the steps. `bunnify spotty-bunny doctor` reports `browser_profiles: yes|no|n/a|unknown` (`unknown` means the probe could not run, not that access is denied).

`status` prints running/pid, whether launchd has loaded the agent, the binary path, the **Python interpreter** launchd will exec (real path for TCC lookups), the application log (`~/.local/share/bunnify/spotty-bunny.log` or `BUNNIFY_SPOTTY_BUNNY_LOG_FILE` / `$BUNNIFY_DATA_DIR`), a suggested log-follow command (`tail --follow=name --retry "<application_log>"`), launchd stdout/stderr paths from the plist, version, and Accessibility / Input Monitoring yes/no. Exit `0` only when the plist exists, the agent is loaded, the process is running, and the plist binary path still exists and is executable.

`install` / `upgrade` prefer `~/.local/bin/spotty-bunny` when present (stable operator wrapper), validate that the plist target exists before bootstrap, warn when the interpreter identity changes (for example pipx → local clone), and remind you to test the Control chord after a successful reload.

### Upgrade

```bash
bunnify upgrade                  # pipx package (preferred)
bunnify spotty-bunny upgrade     # rewrite plist + bounce launchd
```

`upgrade` rewrites the plist when `spotty-bunny` moved (pipx uninstall, venv path / shebang, or `~/.local/bin` wrapper), re-verifies TCC for the new interpreter, warns when the interpreter real path changed, then reloads the agent with `launchctl bootout` and `launchctl bootstrap` so launchd picks up the new ProgramArguments. After moving off pipx or changing Python builds, run `bunnify spotty-bunny upgrade`: it walks you through re-granting Accessibility and Input Monitoring to the new interpreter. Package updates stay on `bunnify upgrade` (`pipx upgrade bunnify`); run that first, then `bunnify spotty-bunny upgrade` so launchd does not keep a stale binary path.

### Diagnose a dead hotkey with `bunnify doctor`

The About panel's text is selectable, so you can copy it (Cmd-C). When the local server is the one the Bunnify LaunchAgent runs (the URL is this machine, the port is the plist's, and the process listening there is the one the LaunchAgent manages), About also says where that server runs from (the pipx install, a source checkout or something else). For a source checkout it says to update that checkout instead of suggesting a plain `bunnify-server upgrade` that would keep it there; it names the pipx install's `bunnify-server upgrade` (found through `PIPX_BIN_DIR`) as the way to move the server, with `BUNNIFY_SERVER_PROGRAM=auto` in front to clear any pin (a pinned program on any install gets that hint too). For a manually started server, or a LaunchAgent on another port or that does not own the listener, those origin details are left out. `bunnify spotty-bunny diagnostics` prints the About panel's server and build facts (not the update notice or the bookmarks repository's GitHub link), plus the server's program, pin, port and LaunchAgent plist path when that origin applies, as plain text. It reports the CLI's own build, not a running overlay's.

If the chord stops working (classically after a Homebrew Python upgrade or a pipx reinstall), **run `bunnify doctor` first**; it is the supported way to find out what is wrong. It reports server reachability and, when Spotty Bunny is installed or running, checks it too; `bunnify spotty-bunny doctor` runs only the Spotty Bunny part. Exit `0` means doctor found no problem it could verify. When a grant is missing and doctor runs in a terminal, it offers to fix it: it walks through each missing permission pane by pane (as `install` does), then restarts the agent and asks you to confirm the chord works.

`bunnify doctor` also reports on the Bunnify Links app, as a list of checks that each show `ok`, `warn`, `FAIL`, `skip` or `n/a`, a detail and, when something is wrong, a `fix:` line, followed by an `Overall:` verdict. The checks cover whether the app is installed (it is optional, so absent is `n/a`) and current, whether its ad hoc signature verifies, whether the `bunnify` it runs exists and supports `route`, whether a dry-run route through that `bunnify` resolves to a browser, run with the location overrides (`XDG_*`, `BUNNIFY_*`) the app was built with and none of this shell's others (this catches a missing `default_browser`; an app built before that record is probed in this shell's environment, and reinstalling with `bunnify spotty-bunny links install` records it), whether Bunnify Links is the default web browser for both `http` and `https` (naming the current handler of each when it is not), whether Spotty Bunny's daily default-browser check is on for this host (see [CONFIG.md](CONFIG.md#keeping-bunnify-links-the-default-web-browser)), and whether the app's log (which it writes only when a click fails) has failures from the last week. The route probe prefers a link no `url_rules` entry matches, so it usually exercises the `default_browser` fallback, but it falls back to a matched link when every candidate matches (a broad rule such as `*/`), so it does not prove the fallback on its own, and a separate `links_fallback` check `FAIL`s when `default_browser` names no browser or one that is not installed (only a catch-all rule made of `*` characters, such as `*` or `**`, that names a browser waives it, and so must every rule before it, since a narrower catch-all such as `*/` still misses most links and a profile-only rule borrows the browser from `default_browser`). When the app is not installed and `doctor` finds more than one Edge or Chrome profile (the list profile-pinned shortcuts use), the `links_app` line stays `n/a` but adds an offer: Bunnify Links is the default-browser router that opens each clicked link in the right profile, and the line names the install command. The offer is advice only, so it never changes `Overall:` or the exit code, and nothing is offered with one profile or when the profiles cannot be listed (for example without Full Disk Access). Four more checks cover the profiles the app routes to. `links_profiles` `FAIL`s when a profile named in `url_rules` or `default_browser` does not exist in its browser (a misspelled name, listing the profiles that do exist), is ambiguous, or is pinned to a browser that is not installed, using the live list when this terminal can read it and the remembered list otherwise. `links_profile_cache` compares the list the app resolves names from (it has no Full Disk Access, by design, so it reads what a terminal remembered) with the live one: it `FAIL`s when nothing is remembered, when a profile a rule needs exists but the app has not seen it, or when the app would resolve its name to a different profile folder than the live list does (a renamed or moved profile, so links would open in the wrong one), and warns when other profiles were created, renamed or removed since; the fix for both is `bunnify spotty-bunny links install` from a terminal. `links_env` warns when the `XDG_*`, `BUNNIFY_DATA_DIR` and `BUNNIFY_HOST` values the app was built with differ from this shell's, because the app and a terminal then read different config and data. `links_profile_access` says whether this terminal can read each browser's `Local State` and whether the app has a remembered list to use, and warns when this terminal cannot read a browser a rule needs and nothing is remembered for it (Spotty Bunny's own access is the `browser_profiles:` line above). When `config.toml` cannot be read, the profile and cache checks are skipped with the reason while the environment and access checks still run. An app folder whose `Info.plist` cannot be read is a `FAIL`, not an absent app. A `FAIL` makes `doctor` exit `1`; a `warn` does not. The server's `status` (and so `doctor`) now prints `version:` as the build the running server reports, `cli:` as this install's build, and `runs_from:` as where the LaunchAgent runs it from, with a `warning:` when the server is older than the CLI; a same-version build with a different commit and no ordering evidence is flagged as a different build without calling either older; the fix it names is the checkout-aware upgrade only when the agent verifiably owns the listener on that port.

macOS grants Input Monitoring and Accessibility to one specific executable, so when that executable's path or binary changes the old grant silently stops applying. `install` and `upgrade` record the interpreter that was authorized (real path, version, and SHA-256 of the binary); `doctor` never writes that record. Run `install` or `upgrade` once after updating bunnify to start tracking. `doctor` compares the record with the interpreter launchd starts now and reports one of:

- `interpreter_moved`: a different path (for example a new Homebrew patch release).
- `interpreter_modified`: same path, replaced binary.
- `revoked`: same interpreter, grant removed or reset.
- `unrecorded`: no earlier grant on record.

Each comes with System Settings steps and the path to add. For framework Pythons (Homebrew, python.org) that path is the `Python.app` bundle, which System Settings lists as "Python"; the `bin/python3.x` launcher hands off to it, so adding the launcher does not help.

`doctor` also flags a running overlay whose executable (`running_executable`) differs from what launchd would start now, typically the old, already deleted Python after `brew upgrade`. The hotkey keeps working until the overlay restarts (log out, reboot, `upgrade`), then dies, so re-authorize before that. If the interpreter launchd would start was removed outright, `doctor` says so and names the stale plist.

Event tap health: the overlay checks its keyboard event tap every 60 seconds. When macOS has disabled it and re-enabling fails, the overlay rebuilds it, and the failure counter (`reinstall_failures` in `status`) only resets once a later check finds the tap still enabled, so a tap that macOS keeps disabling is counted rather than reported as `ok`. A tap that stays enabled but stops delivering events while the keyboard is in use is marked `silent` and rebuilt the same way; that counter resets only after the tap records a real event. A launchd restart publishes `reinstall_failures: 0` for the new process before that tap records an event, and silent recovery stays pending until a real event, so a zero counter alone does not confirm recovery. Secure Input (password fields, the lock screen, Secure Keyboard Entry) withholds keys from the tap, so the overlay samples it every 5 seconds and skips the silent check while it is on and for 90 seconds after the overlay last saw it. The event-tap callback records key and chord activity in memory, and a 5-second timer on the main run loop's common modes writes the health snapshot, so the callback does not write that file on a completed hotkey and the snapshot still updates during menu tracking or a modal dialog. A clean exit writes any chord timestamp still waiting for that timer. A quiet tap is rebuilt only after two health checks still see it silent, and keyboard activity anywhere in the preceding check interval counts as typing. An idle check keeps that suspicion until the tap records an event or Secure Input explains the quiet. When that snapshot still looks silent only because the timer has not written the resumed typing yet, `doctor` waits for one persist interval, rechecks the running overlay pid, and reads the snapshot again. A silent rebuild ignores the event recorded before the rebuild, and a later snapshot write does not replace `disabled` or `missing` with `ok` from that earlier event. A chord recorded before the rebuild can still be written to the snapshot, but it does not confirm that the replacement tap is delivering events. On macOS, `doctor` checks the shell GitHub credential (`GITHUB_TOKEN` or `GH_TOKEN` when set, otherwise the shell `gh` login) and, when the Spotty Bunny LaunchAgent is installed, the LaunchAgent `gh auth token` separately, because the agent does not inherit `GITHUB_TOKEN`, `GH_TOKEN`, `GH_CONFIG_DIR`, or the shell `PATH`. Both lookups ask `gh` for the `github.com` token. Doctor also probes `/user/orgs` so an SSO or scope failure is not reported as `token: ok`. A rebuild, wake, or launchd restart keeps silent-tap recovery pending until the tap records a real event, including when a failed rebuild left the snapshot `disabled` or `missing`. The overlay keeps the Secure Input grace in memory even if the health snapshot cannot be written, and it writes that snapshot with mode `0600`. After 3 consecutive failed checks the overlay logs one `ERROR` line ("event tap stuck disabled or silent…") and exits so launchd starts a fresh process, including when the health snapshot cannot be written, **unless** doctor would diagnose a TCC grant problem (`interpreter_moved`, `interpreter_modified`, `revoked`, or `unrecorded`). In that case KeepAlive thrash cannot help: under launchd the overlay stays up, keeps trying a rebuild each minute (in case a re-grant took effect without a process restart), and logs `bunnify doctor` / re-authorize steps once. After you re-authorize in System Settings, run `bunnify spotty-bunny upgrade` so launchd starts a fresh process that sees the new grant (macOS often keeps the old Input Monitoring answer until relaunch). A foreground `spotty-bunny` still exits with the usual “could not listen…” stderr when the tap cannot be created, so the CLI walkthrough is unchanged. `status` prints a `hint:` line and `doctor` a `problem:` line whenever the tap is not `ok` or the counter is non-zero; missing grants are the usual cause, and `doctor` offers the walkthrough above. `doctor` also fails when a live overlay's tap is silent while the keyboard is in use, and when the health snapshot names a different pid than the running overlay. When the grant diagnosis is `ok` and a later `problem:` line is printed, `diagnosis:` reports `problem`; `revoked`, `interpreter_moved`, and the other grant states keep their own `diagnosis:` value.

How permissions are checked (`permissions_source`): a launchd-started overlay records its own Accessibility and Input Monitoring status, and `doctor` uses that report when it comes from the live process and is recent. Otherwise, for example when the overlay is not running or was started from a terminal, `doctor` runs the interpreter as a short-lived launchd job (`launchd probe`), so the result reflects the interpreter's own grants rather than your terminal app's.

### Uninstall

```bash
bunnify spotty-bunny uninstall
```

`uninstall` boots the agent out, removes the plist, stops a leftover overlay process, and clears the pid file. It does not delete the application log or your bookmarks. If the agent was never installed, it still succeeds.

To stop the overlay **without** removing the LaunchAgent, right-click the bunny icon and choose **Quit**. That exits the process and boots the agent out so KeepAlive cannot immediately respawn it. The plist stays; the agent starts again at next login (`RunAtLoad`) until you `uninstall`.

The same menu always lists **Check for Updates**, which forces an immediate PyPI lookup instead of waiting for the daily cache and reports the result (up to date, a new release, or "running an older build than what's installed"). It also lists **Install** when the LaunchAgent is missing (then quits so launchd owns the overlay). When the agent is installed it offers **Uninstall** (confirms, then removes the plist before booting the agent out) and **Upgrade** whenever a newer PyPI release is known *or* this running overlay predates what's currently installed (`pipx upgrade` if needed, rewrite the plist for the current binary, then quit so KeepAlive relaunches — this also fixes a stale overlay even when PyPI has nothing new). Items are listed A–Z by title.

Invoking `bunnify` reuses a running local server and Spotty Bunny overlay when they match this CLI's commit. If either is missing it is started; if either is running an older or different commit, the CLI offers to restart it.

Spotty Bunny checks PyPI at most once per day (cached as `pypi-latest.json` under the data directory). When this install is behind, the bunny icon shows a small up-arrow badge and About includes “Update available: …”.

### Using the overlay

Hold **one** modifier key, then press the **other** on the same side to show the search box (auto by default; `bunnify spotty-bunny hotkey` shows or changes the chord — see `spotty_bunny_hotkey` in `docs/CONFIG.md`). Esc (or the same chord again) hides it. Up/down walks the CLI REPL history file (`platformdirs` cache `bunnify/repl_history`). Tab uses the same completers as the CLI (`FirstTokenFuzzyCompleter` / `ShortcutCompleter`) and lists matches under the field. GitHub-backed parameter completions (e.g. `repoh <repo>`) need `gh` installed (or `GITHUB_TOKEN`/`GH_TOKEN`). If `gh` is missing, the overlay shows install guidance; macOS admins with Homebrew are offered `brew install gh`. See `docs/CONFIG.md`. Enter resolves via `/api/resolve/` (same as browser search: unknown text opens a Google query) and opens the URL in the default browser. Ctrl-C in a foreground terminal quits. Startup prints the log file path on stderr (`spotty-bunny: logging to …`). Default log level is **INFO** (use `--verbose` for per-key tap debug). Launchd stdout/stderr under `~/Library/Logs/` are separate from that application log.

The search box is centered on the **main display** (menu-bar monitor), with a small bunny icon to the right of the field. **Left-click** the icon for the About card: version, commit, license, Bunnify source, a hyperlink to your bookmarks file (`BUNNIFY_BOOKMARKS` or `~/.config/bunnify/bookmarks.json`), the GitHub repo when that file lives in a git checkout whose `origin` is GitHub, whether Spotty Bunny is using a **local** or **remote** server (with its URL from `config.toml`), and an **Update available** line when PyPI is newer. An up-arrow badge on the bunny also marks an outdated install. **Right-click** the icon for **Quit**, **Uninstall**, and (when outdated) **Upgrade**.

If the chord does nothing, run with `--verbose` and watch stderr (or the application log). Lines named `tap …` show whether key events arrive. If none appear while you press keys, grant **Accessibility** and **Input Monitoring** to the Python that `uv run` / pipx uses (often `.venv/bin/python` or the pipx venv interpreter), not only Terminal.app, in System Settings → Privacy & Security, then re-run. If events arrive but `fired=True` never appears, HID may still miss right Control (`hid R=False`); Spotty Bunny also uses device flag bits and the event keycode. Re-run `--verbose` after this fix.

On macOS, starting the **`bunnify` interactive REPL** (no query args) also starts `spotty-bunny` in the background when it is not already running.

## Spotty Bunny (Windows)

pywin32 is installed automatically on Windows. Bare `spotty-bunny` still runs the overlay **in the foreground**. There is no macOS-style TCC permission step: the Scheduled Task is the only moving part, and only the dual-Control chord actually works (`auto`/`control` resolve to it; `option`/`command` fall back to Control with a logged warning).

### Install

Requires [pipx](https://pipx.pypa.io/) on `PATH`. Install bunnify and start the local server before the overlay task:

```powershell
pipx install bunnify
bunnify setup                      # local server + /health (interactive)

spotty-bunny                       # foreground overlay
bunnify spotty-bunny               # same (reserved CLI token)
bunnify spotty-bunny install       # Scheduled Task (LogonTrigger + RestartOnFailure)
bunnify spotty-bunny status
```

`install` resolves the `spotty-bunny.exe` binary (preferring `%USERPROFILE%\.local\bin\spotty-bunny.exe`, then whatever `spotty-bunny` is on `PATH`), registers a Scheduled Task named "Bunnify Spotty Bunny" with a `LogonTrigger` (approximating launchd's `RunAtLoad`) and a bounded `RestartOnFailure` (999 restarts, 1 minute apart — an approximation of launchd's unconditional `KeepAlive`, not identical semantics), runs the task once, and waits for the overlay to report itself running. A failed install restores whatever Scheduled Task configuration existed before the attempt (or removes the non-functional registration on a fresh install) rather than leaving Spotty Bunny half-installed.

`status` prints running/pid, whether the Scheduled Task is registered and running, the binary path, the application log — Bunnify doesn't special-case Windows for its data directory, so this is still `~\.local\share\bunnify\
spotty-bunny.log` (i.e. under your user profile, XDG-style) unless `BUNNIFY_SPOTTY_BUNNY_LOG_FILE` / `$BUNNIFY_DATA_DIR` override it — suggested log-follow commands (PowerShell `Get-Content -Wait` and `type`), version, and the keyboard-hook health (`tap:`) with the last chord timestamp. Exit `0` only when the task is registered, the process is running, and the binary path still exists and is executable — there is no `interpreter:`/`accessibility:`/`input_monitoring:` line the way macOS's `status` has, since neither concept applies here.

### Upgrade

```powershell
bunnify upgrade                    # pipx package; also refreshes an installed task
bunnify spotty-bunny upgrade       # re-register the task + bounce it, by itself
```

`bunnify upgrade` refreshes an already-installed Windows Scheduled Task automatically after the pipx package upgrade, the same way it refreshes macOS LaunchAgents — `bunnify spotty-bunny upgrade` is only needed if you want to re-register the task on its own, without also upgrading the pipx package. Either way, `upgrade` rewrites the task for the current binary, runs it once, and waits for the new instance to come up, with the same rollback-on-failure behavior as `install`.

### Uninstall

```powershell
bunnify spotty-bunny uninstall
```

`uninstall` deletes the Scheduled Task, stops a leftover overlay process, and clears the pid file. It does not delete the application log or your bookmarks. If the task was never registered, it still succeeds. A genuine deletion failure (for example, the task was registered from an elevated shell and this session lacks rights) is reported as a failure rather than claiming success while the task — and the overlay it will relaunch at the next logon — are actually still there.

To stop the overlay **without** removing the Scheduled Task, right-click the bunny icon and choose **Quit**. The task stays registered and starts again at the next logon until you `uninstall`.

The right-click menu (Check for Updates, Install/Uninstall/Upgrade, Quit) and left-click-for-About behavior are the same as macOS's — see [Using the overlay](#using-the-overlay) above for the shared parts (hotkey chord aside: Windows only supports dual-Control).

### Antivirus and SmartScreen

Spotty Bunny's chord detection uses a low-level keyboard hook (`WH_KEYBOARD_LL`), installed via `SetWindowsHookExW`. That API shape — a hook that sees every keystroke system-wide — is a well-known heuristic trigger for antivirus software and Windows SmartScreen, especially on an unsigned binary from a pipx install rather than a signed installer. The hook is listen-only: it always calls `CallNextHookEx` to pass every event through unmodified, so it can detect the configured chord but never intercepts, alters, or blocks a keystroke — nothing about it resembles a keylogger's actual behavior, even though the API surface looks similar to one. If Windows shows a SmartScreen prompt on first run, click **More info**, then **Run anyway**. If antivirus software flags or quarantines the binary, check its quarantine/history log for the exact file path and restore it; adding an antivirus exclusion for that path is a troubleshooting step for after you've confirmed the binary is the one pipx installed, not a default recommendation.

## macOS LaunchAgent

The **server** agent (`com.thehcma.bunnify`) is separate from Spotty Bunny (`com.thehcma.bunnify.spotty-bunny`). On macOS, **local** `bunnify setup` and `bunnify onboard` install the server LaunchAgent (KeepAlive + RunAtLoad) so the API comes back after login without a manual `bunnify-server`. Prefer the commands below over copying the example plist by hand:

```bash
bunnify setup                      # local → server LaunchAgent + /health
bunnify-server install --port 8000 # refresh / install server agent only
bunnify-server status
bunnify-server upgrade             # rewrite plist for the current binary
bunnify stop                       # boot out the agent and stop the listener
bunnify-server uninstall           # remove the LaunchAgent plist
```

`install` writes `~/Library/LaunchAgents/com.thehcma.bunnify.plist` from [`etc/launchd/com.thehcma.bunnify.plist.example`](https://github.com/the-hcma/bunnify/blob/main/etc/launchd/com.thehcma.bunnify.plist.example) with **ProgramArguments** pointing at `bunnify-server --foreground --noninteractive --port … --pid-dir …/run/launchd`, then bootstraps it and waits for `/health`.

On macOS setup, a healthy server whose build matches this CLI is **reused** only when the LaunchAgent plist is already installed; otherwise setup installs the agent so the server survives logout/reboot (legacy managed subprocesses are stopped first).

For a **remote** base URL, setup and onboard do **not** install the server agent. They probe `/health`; if the host is unreachable they warn and ask whether to continue saving prefs / installing Spotty Bunny anyway.

Prefer `bunnify spotty-bunny install` for the overlay agent. After `bunnify upgrade`, both LaunchAgents are refreshed automatically when installed (`bunnify-server upgrade` / `bunnify spotty-bunny upgrade` still work for a manual bounce). Manual `launchctl` (only if you need it):

```bash
launchctl bootstrap "gui/$(id -u)" \
  ~/Library/LaunchAgents/com.thehcma.bunnify.plist
launchctl bootout "gui/$(id -u)/com.thehcma.bunnify"
launchctl bootstrap "gui/$(id -u)" \
  ~/Library/LaunchAgents/com.thehcma.bunnify.spotty-bunny.plist
launchctl bootout "gui/$(id -u)/com.thehcma.bunnify.spotty-bunny"
```

Ensure `~/.config/bunnify/bookmarks.json` exists before loading the server agent. Confirm that the chosen port is free unless you override `--port`.

## Troubleshooting

- Health check fails: inspect `~/.local/share/bunnify/bunnify.log` and the managed run directory's `bunnify-startup.log`, then retry `bunnify setup`.
- Port occupied: stop that service or accept the interactive retry to choose an ephemeral port. Noninteractive mode never kills an unrelated process.
- Stale managed process: run the manual `--stop --pid-dir` command above and rerun setup.
- Remote unreachable: setup/onboard warn and ask for confirmation before saving a remote URL or installing Spotty Bunny. The CLI does not switch to local automatically. Fix the network/server or run `bunnify setup` and choose **local** (laptop) or a healthy remote URL. Update Chrome’s search engine to the same `base_url` (see [CHROME_SETUP](../CHROME_SETUP.md)).
