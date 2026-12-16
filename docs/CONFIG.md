# Bunnify configuration

`bunnify.json.example` at the repository root is the single source of truth for the template for creating your personal bookmarks file. It ships Google properties (Search, Gmail, Calendar, YouTube, Drive, Docs, and related), generic GitHub shortcuts, and a `bun` key for this repository’s source.

## XDG layout

Bunnify stores user configuration under `$XDG_CONFIG_HOME/bunnify`, defaulting to `~/.config/bunnify` when `XDG_CONFIG_HOME` is unset:

- `bookmarks.json` contains personal shortcuts (required before server start).
- `config.toml` contains persistent CLI/server preferences (`mode`, `base_url`, `local_port`), the Spotty Bunny hotkey chord (`spotty_bunny_hotkey`), and the default browser profile (`default_browser`, `default_browser_profile`, `default_browser_prompt`), and whether Spotty Bunny watches that Bunnify Links stays the default web browser (`default_browser_check`). Not environment variables — edit the file directly, or use `bunnify setup` / `bunnify spotty-bunny hotkey`. A legacy `config.env` (or the old `BUNNIFY_MODE`/`BUNNIFY_BASE_URL`/ `BUNNIFY_LOCAL_PORT` environment variables) is migrated into `config.toml` once, automatically, the first time it's read. See [`config.example.toml`](../config.example.toml) at the repository root for an annotated example of every key.
- `run/` contains PID and port files for CLI-managed servers. On macOS the server LaunchAgent uses `run/launchd/` (see [LOCAL.md](LOCAL.md)).

Writable data (logs, SQLite, Spotty Bunny’s daily PyPI check cache `pypi-latest.json`) lives under `$XDG_DATA_HOME/bunnify` or `BUNNIFY_DATA_DIR`.

These files are user data and are not tracked by Git.

## Setup

When `bookmarks.json` is missing, interactive `bunnify setup` (and other prompting CLI paths) offer to install the example bookmarks. Decline that prompt if you prefer to create the file yourself:

```bash
mkdir -p ~/.config/bunnify
curl -fsSL https://raw.githubusercontent.com/the-hcma/bunnify/main/bunnify.json.example \
  -o ~/.config/bunnify/bookmarks.json
```

In a development checkout you can instead `cp bunnify.json.example` from the repo root.

After install, edit that file directly to personalize shortcuts. The managed local server watches the bookmarks file and reloads on change (`watch_bookmarks`). The CLI resolves shortcuts through the server, so edits apply once the watcher reloads; in the interactive REPL run `refresh` to update Tab completion. Non-interactive starts (`bunnify-server --noninteractive`, CI, etc.) never seed automatically — create the file first.

Run `bunnify setup` to write verified settings. Existing base-URL-only files remain supported; they are interpreted as remote mode.

## Environment variables

- `XDG_CONFIG_HOME` changes the configuration root.
- `BUNNIFY_BOOKMARKS` overrides the bookmarks file path.
- `BUNNIFY_EDIT_MODE` selects `vim` or `emacs` CLI editing keys.
- `BUNNIFY_LOG_LEVEL`, `BUNNIFY_LOG_CONSOLE`, and `BUNNIFY_LOG_FILE` configure server logging.
- `BUNNIFY_SERVER_PROGRAM` controls which `bunnify-server` the macOS server LaunchAgent runs. Without it, `bunnify-server install` and `upgrade`, and `bunnify upgrade`, pick in this order: the `bunnify-server` beside the interpreter running the command (so an upgrade from the pipx install runs pipx), then the first one on `PATH`, then `python -m app.server_cli`. Set it to a path to pin that program on purpose (for example a source checkout): the pin is recorded in the plist and kept by later upgrades until you run one with `BUNNIFY_SERVER_PROGRAM=auto`. `upgrade` prints `program changed: <old> -> <new>` when it moves the agent, and says so when a pinned program has gone missing.
- `BUNNIFY_SPOTTY_BUNNY_LOG_FILE` overrides the Spotty Bunny log path (default `$BUNNIFY_DATA_DIR/spotty-bunny.log`, or `~/.local/share/bunnify/spotty-bunny.log`). `spotty-bunny --log-file` also sets it. Rotation matches the server (10 MiB, 5 backups).

`BUNNIFY_MODE`, `BUNNIFY_BASE_URL`, and `BUNNIFY_LOCAL_PORT` are **not** read at runtime anymore — set `mode` / `base_url` / `local_port` in `config.toml` instead (`bunnify setup` writes it for you). Those variables are still recognized once, read-only, to migrate an old `config.env` (or bare environment variables from very old installs) into `config.toml`.

## Spotty Bunny hotkey chord

`spotty_bunny_hotkey` in `config.toml` selects the modifier chord that shows the overlay: `auto` (default — Option on laptops with no external keyboard attached, Control when one is), `control`, `option`, or `command`. View or change it with:

```bash
bunnify spotty-bunny hotkey
bunnify spotty-bunny hotkey option
```

Each chord is held-left-tap-right (or the reverse) of the *same* modifier — e.g. hold left Control, tap right Control. Default (`auto`) keystrokes:

| Keyboard attached | Chord used | Keystroke |
|---|---|---|
| Built-in only (no external keyboard) | Option | Hold left Option, tap right Option (or the reverse) |
| External keyboard present (USB/Bluetooth) | Control | Hold left Control, tap right Control (or the reverse) |

Auto-detection is re-checked on each periodic tap health check, so plugging in (or unplugging) an external keyboard is picked up without a restart. Pinning a choice (`control` / `option` / `command`) always uses both copies of that modifier regardless of what's attached.

On **Windows**, only dual-Control actually works: `auto`/`control` resolve to it, and `option`/`command` fall back to Control with a warning logged rather than inventing an Alt or Windows-key chord.

## Bookmark schema

Each entry in `bookmarks.json` is an object with:

- `description` — short label shown in the REPL and web UI.
- `url` — target URL or path template. Placeholders use `#{name}` (for example `https://github.com/#{repo}/pull/#{pr_number}`).
- `defaults` (optional) — map of placeholder names to default values. Keys listed here are optional at the CLI/REPL.
- `complete` (optional) — declares Tab-completion behavior per placeholder instead of relying on parameter-name heuristics alone. Loaded with bookmarks, validated on import, and exposed through `/api/keys/` for the CLI and shell wrappers.
- `browser` (optional) — open this shortcut in a specific Edge/Chrome browser and/or profile instead of the system default. See [Browser and profile](#browser-and-profile).

### Browser and profile

Without a `browser` block a shortcut opens in the system default browser with its default profile. Add one only for shortcuts that must open somewhere specific:

```json
"brk-dash": {
  "description": "BRK dashboard",
  "url": "https://example.com/dashboard",
  "browser": { "app": "edge", "profile": "Work-BRK" }
}
```

- `app` — `edge` or `chrome`. Omitted means the system default browser.
- `profile` — the profile's exact display name as shown in the browser's profile picker (case-sensitive), or the account signed in to it, which is an email and is matched case-insensitively (`"profile": "me@example.com"`). The email is usually the better handle: it survives a rename and is the same on every machine that has that account signed in. Directory names such as `Profile 1` are not accepted because they differ between machines.
- At least one of the two is required inside the block.

| Set | Opens in |
|-----|----------|
| `app` only | that browser, in the profile it opens by default (Bunnify passes no profile, so this is usually the last-used one) |
| `app` + `profile` | that browser and profile |
| `profile` only | the system default browser, which must be Edge or Chrome, in that profile |

The default browser is read from macOS LaunchServices (`https` handler) or the Windows `UserChoice` registry key.

There is no fallback: if the browser is not installed, the profile does not exist (the error lists the available profile names and their accounts), two profiles share the name, one account is signed in to two profiles, a display name is also another profile's account email (an email is checked against both, and Bunnify never guesses between them), or a profile-only shortcut finds a default browser that is not Edge or Chrome, Bunnify reports the error and opens nothing.

`bunnify --dry-run` (and `--print-url`) does not launch anything but still validates the browser and profile and prints `browser: Edge, profile "Work-BRK"` on stderr.

Supported on macOS and Windows, from the `bunnify` CLI and Spotty Bunny. Typing a shortcut into the browser address bar cannot honor `browser`: the server only returns a redirect to whichever browser sent the request.

### Finding your browser profiles

A profile is identified by its display name, exactly as the browser shows it in its profile picker (case-sensitive), or by the account signed in to it (an email, case-insensitive). List the profiles Bunnify can see on this machine with:

```bash
bunnify browsers
```

It prints, for each installed Edge and Chrome, every profile's display name, the signed-in account, and its on-disk directory (`Default`, `Profile 1`, …), and marks the default you configured. Use the **display name** or the **account email** shown beside it in `browser.profile`, not the directory.

You can also look inside the browser: open `edge://settings/profiles` (or `chrome://settings/manageProfile`) to see and rename profiles, and `edge://version` (or `chrome://version`) to see the current profile's on-disk path.

Two profiles with the same display name cannot be told apart, so Bunnify refuses to use that name until you rename one of them in the browser. The same goes for an account email that is signed in to two profiles, or that is also another profile's display name: sign one profile out of the shared account, rename the profile whose display name is that email, or pin the one you mean by a display name that matches only it.

### Default browser and profile

Pinning every shortcut is tedious, so set a default in `config.toml` (it lives there, not in the shared bookmarks, because profile names differ between machines):

```toml
default_browser = "edge"
default_browser_profile = "Work"
```

`default_browser_profile` takes the same two forms as a shortcut's `profile`: a display name or the account email (`default_browser_profile = "me@example.com"`). `bunnify browsers` marks the matching profile either way.

That top-level pair applies to every machine that reads this file. To give one machine its own default, see [Using one config on several machines](#using-one-config-on-several-machines).

You can also choose it interactively. This saves it for **this machine** only:

```bash
bunnify browsers default          # this machine only
bunnify browsers default global   # the all-machines default
```

| Shortcut has | Opens in |
|--------------|----------|
| no `browser` block | the default browser and profile (with only `default_browser_profile` set, the system default browser, which must be Edge or Chrome and have that profile) |
| `browser` with only `app`, same browser as the default | that browser, in the default profile when the default sets one (a browser-only default leaves it in the profile the browser opens by default) |
| `browser` with only `app`, a different browser | that browser, in the profile it opens by default |
| `browser` with only `app`, and a default with only `default_browser_profile` | that browser, in the profile it opens by default (a profile-only default is not applied to a browser-only pin) |
| `browser` with a `profile` | exactly what the block says |

A `browser` block that names a profile always wins; the one exception is a block naming only the same browser as the default, which opens in the default profile instead of the browser's last-used one. With no default set, nothing changes: unpinned shortcuts open in the system default browser. The default applies on macOS and Windows and is ignored elsewhere. `default_browser` must be `edge` or `chrome`; a typo is an error rather than a silent fallback, and so is a `config.toml` that cannot be parsed (every command reads `base_url` from the same file and already stops on that), because opening in the wrong profile silently would hide the mistake.

`bunnify onboard` lists the profiles it finds after the other install steps and asks whether to use one as the default for this machine. Press Enter to decide later (it asks again next time), pick a number to save it, or answer `n` to never ask on this machine: that sets `default_browser_prompt = false` in this machine's table.

### Keeping Bunnify Links the default web browser

On macOS another app can quietly take over as the default web browser (an update, a browser's own "make default" prompt), after which clicked links skip `url_rules`. Spotty Bunny checks the `http` and `https` handlers at login and then daily, and when Bunnify Links has lost them it shows one alert (at most once a day) that names the browser the links now go to (Edge, Chrome, Safari and so on, or the app's bundle id when it is not a well-known browser) and asks whether you changed it on purpose. The buttons are **Restore Bunnify Links**, which opens System Settings (Desktop & Dock, Default web browser) because macOS only lets you make that change yourself and asks you to confirm it, **I changed it on purpose**, which sets `default_browser_check = false` in this machine's `[hosts.<name>]` table so it never asks again here, and **Remind me tomorrow**. It only asks when you use the routing: the Bunnify Links app is installed and either this check has seen it as the default on this machine or `url_rules` are configured (so a default that was taken over before you upgraded, with no `url_rules`, is not asked about). Set `default_browser_check = false` at the top level to turn it off on every machine, or in one `[hosts.<name>]` table for one machine (the host's value wins). `bunnify doctor` reports the current `http` and `https` handlers (by their common names, such as Edge or Safari) and whether the check is on, and `bunnify status` prints a `default_browser:` and a `default_browser_check:` line when the app is installed. Both read the setting from the configuration the Bunnify Links app runs with, because that is what the running check uses; `--env-file` only applies to `status` when the app recorded no overrides.

### Using one config on several machines

If the same `config.toml` is shared between machines (for example checked out from a git repository), put each machine's own choice in a `[hosts.<name>]` table and keep the top-level keys as the default for every machine whose table does not set `default_browser` or `default_browser_profile` (a table with only, say, `default_browser_prompt` still falls back to them):

```toml
# every machine without its own table
default_browser = "edge"
default_browser_profile = "Personal"

[hosts.BRKT-MAC-CX6LJXFCQK]
default_browser = "edge"
default_browser_profile = "hcma @ BRK Tech"

[hosts.home-mini]
default_browser = "chrome"
default_browser_profile = "Me"
```

- **Which table is mine.** `bunnify browsers` prints `This host: <name>`; that is the table name to use. On macOS it is the Bonjour name (`scutil --get LocalHostName`), elsewhere the short hostname. Matching ignores case. Set `BUNNIFY_HOST` to override it, for example when two machines share a name. The override only applies to commands run in the shell that exports it: on macOS the Spotty Bunny and server LaunchAgents start with a fixed environment (just `PATH`), so they always use the system host name. Use `BUNNIFY_HOST` to try a table from the command line, and name the table after the real host for the agents to use it.
- **A host's table replaces the pair.** If a machine's table sets `default_browser` and/or `default_browser_profile`, those replace the top-level pair as a whole, so a browser is never paired with another machine's profile. Keys a table does not set are not inherited for the browser/profile pair.
- **`default_browser_prompt`** follows the same rule: this machine's table wins, otherwise the top-level value.
- **Writing it for you.** `bunnify browsers default` and the `bunnify onboard` step write this machine's table and leave everything else (other machines, the top-level default, and comments outside this machine's table) untouched; comments inside this machine's own table are lost if clearing leaves it empty and it is removed. `bunnify browsers default global` writes the top-level keys. Choosing `c` on a machine removes only that machine's `default_browser` and `default_browser_profile` (its table goes away if nothing else is left in it, and other keys such as `default_browser_prompt` stay), so it falls back to the top-level default.

Only the machine's own table is read, so a table for another machine has no effect here.

#### Shared bookmarks and per-machine profiles

A shortcut's `browser` block lives in the shared `bookmarks.json`, so it names a profile that may only exist on one of your machines (a work laptop, say). On a machine without that profile Bunnify opens nothing and says why instead of guessing:

```text
Edge has no profile named "hcma @ BRK Tech" on this machine (home-mini). This shortcut was
probably set up for a different machine (for example a work laptop), so nothing was opened.
Profiles here: "Personal" (me@example.com). To use it here, create or rename a profile with
that exact name, or point the shortcut at one of these.
```

It never falls back to another profile, because opening a work-only page in the wrong profile is worse than not opening it.

### Routing links with `url_rules`

A shortcut can pin a profile, but a link that is only text (one an agent printed, one in a document) opens in the system default browser and profile. `bunnify route <url>` opens one web link in the browser and profile that the first matching rule in `config.toml` names:

```toml
[[url_rules]]
match = "github.com/brk-tech-*"
profile = "hcma @ BRK Commons"

[[url_rules]]
match = "github.com/enterprises/brk-tech*"
browser = "edge"
profile = "hcma @ BRK Commons"
```

```bash
bunnify route https://github.com/brk-tech-labs/engage
bunnify route --dry-run https://github.com/brk-tech-labs/engage   # prints the URL, and `browser: Edge, profile "hcma @ BRK Commons"` on stderr
```

- **`match`** is a case-insensitive glob (`*`, `?`, `[seq]`) over the link's host plus path: no scheme, query, fragment or port. `github.com/brk-tech-*` matches `https://GitHub.com/BRK-Tech-Labs/engage?tab=readme`. It does not match `https://github.com` itself, which has no path.
- **`browser` and/or `profile`** work as in a shortcut's `browser` block (display name, case-sensitive, or the signed-in account email, case-insensitive). A rule with only a `profile` borrows the browser from `default_browser`; a rule that names a browser (with or without a profile) does not need the default to be valid, so a typo there never stops such a link.
- **First match wins.** Put the specific rules first.
- **Links no rule matches** open in the default browser and profile from [Default browser and profile](#default-browser-and-profile).
- **Only `http` and `https` links** are routed; anything else is refused.
- **One config, several machines.** A `[[hosts.<name>.url_rules]]` list replaces the top-level list as a whole on that machine, and `url_rules = []` in a host table turns routing off there. See [Using one config on several machines](#using-one-config-on-several-machines).

There is deliberately no fallback to the system default browser: the command is meant to be what a system-wide "default browser" hands links to, and asking the system which browser is the default would then ask bunnify itself. A link that needs the default browser, because no rule matches and no default is set, or because the rule and the default name only a profile, is refused with an error that says what to set, and nothing opens. Malformed rules (an unknown key, a `match` with a scheme, a `browser` other than `edge` or `chrome`) are errors too, naming the rule's position.

### macOS: routing every clicked link (the Bunnify Links app)

`bunnify route` only runs when something calls it. On macOS, `spotty-bunny install` and `spotty-bunny upgrade` also build a small app, `~/Applications/Bunnify Links.app`, that claims `http` and `https` links and runs `bunnify route <url>` for each one. It is a stand-in because macOS picks the default browser by app bundle, and Spotty Bunny itself runs inside Homebrew's `Python.app`, which cannot be one. `spotty-bunny uninstall` removes it, and `spotty-bunny status` has a `link_handler:` line.

A script can ask macOS to change the default browser but cannot confirm it for you, so the last step is yours: **System Settings → Desktop & Dock → Default web browser → Bunnify Links**. After that, links clicked in other apps go through your `url_rules`.

```bash
spotty-bunny links status      # installed? current? the default browser? can its bunnify route?
spotty-bunny links install     # build, sign and register it without restarting the service
spotty-bunny links uninstall   # also what spotty-bunny uninstall runs for the app
```

Uninstalling while Bunnify Links is the default web browser (for `http` or `https`) first asks macOS to hand the default back to Safari, then removes the app, and says what happened. macOS then shows its own confirmation, so the command tells you to answer it and waits up to a minute, re-reading the default to see whether it took. When it did not (you declined or did not answer, macOS refused, or Safari was not found), the message tells you to choose a browser in **System Settings → Desktop & Dock → Default web browser**, and the app is removed anyway. Only the `http` and `https` handlers change, and nothing is switched when Bunnify Links is not the default.

The app has no Full Disk Access, so it cannot read the browser's profile list itself. Whenever bunnify can read it (opening a browser-pinned shortcut or `bunnify route` from a terminal, `spotty-bunny links install`, `spotty-bunny install`, or `spotty-bunny upgrade`; listing profiles with `bunnify browsers` does not save them), it remembers the profile names, and the account each profile is signed in to, in `browser-profiles-<id>.json` files (one per browser) in the data directory, and the app resolves names and account emails from that. After you create, rename or sign in a browser profile, run `spotty-bunny links install` from a terminal to refresh the list. A list saved by an earlier Bunnify holds no accounts: it keeps resolving display names, and a pin by email starts working after the next terminal run rewrites it (`bunnify doctor` says so when that is what is missing).

Because macOS hands HTML files to the default browser too, double-clicking a local `.html` file while Bunnify Links is the default shows a notification instead of opening it; open such files from your browser's File menu. The app also carries the `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `BUNNIFY_DATA_DIR` and `BUNNIFY_HOST` values that were set when it was installed, so it reads the same config and data as a terminal; reinstall it (`spotty-bunny links install`) after changing them. Errors the app hits are appended to `~/Library/Logs/bunnify-links.log`.

`links status` also checks that the `bunnify` the app runs still exists, is executable and has `route`. When it does not, the app is reported as `broken` with a `problem:` line and a fix, and the command exits `1`, because every clicked link would fail while the app itself still looks current.

The installer first checks, with a `--help` that runs nothing, that the `bunnify` it bakes in supports `route`, and refuses, leaving any existing app unchanged, when it doesn't, for example a release older than the one that added it, because the app would then be the default browser and every click would fail.

Set a `default_browser` first (`bunnify browsers default`): routing never asks the system for its default, so a link that no rule matches and has no default to fall back on opens nothing, and the app shows a notification saying why. To go back, choose your usual browser in System Settings again.

### macOS: reading profile names from Spotty Bunny

Resolving a profile name means reading the browser's `Local State` file, which macOS protects as another app's data. A terminal you have granted access can read it, but Spotty Bunny runs under launchd and needs its own grant, or a profile shortcut fails with `Cannot read browser profiles … Operation not permitted`.

Grant **Full Disk Access** to the executable launchd starts: the real Python executable behind the pipx virtual environment (the path `spotty-bunny status` prints on its `interpreter:` line, for example a `…/bin/python3.14`), **not** the `Python.app` bundle it hands off to:

```bash
spotty-bunny status      # the "interpreter:" line is the path to add
open "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"
open -R "<that path>"    # reveal it in Finder, then drag it into the list
spotty-bunny upgrade     # restart so the new grant applies
```

`spotty-bunny doctor` reports `browser_profiles: yes|no|n/a|unknown` using the same launchd path as the agent, for the browser your default profile uses (both browsers when none is configured) (`no` means macOS denied the read, `n/a` means there is no Edge/Chrome profile data to read, and `unknown` means the probe itself could not run, so it says nothing about access). It treats a `no` as a problem when a default profile is configured and as a hint otherwise, because it cannot see which shortcuts pin a profile on the server. `spotty-bunny install`/`upgrade` warn when a default profile is configured but unreadable. Full Disk Access is a broad permission for that Python, so grant it only if you use profile shortcuts or a default profile; without them nothing needs it. Granting only the `Python.app` bundle may not be enough: grant the executable that `spotty-bunny status` prints on its `interpreter:` line. If the profile list stays blocked after you grant it and restart, `spotty-bunny doctor` says so. The grant is for that exact path, which includes the Python version, so check it again after Homebrew upgrades Python.

### `complete` map

Keys in `complete` must match placeholder names in `url`. Each value is an object with a required `kind` and optional fields depending on the kind:

| Kind | Completes | Optional fields |
|------|-----------|-------------------|
| `github_org` | org/login names | — |
| `github_repo` | repo short name or `owner/name` | `org` — fixed org → short repo names; omitted → `owner/name` from the authenticated user's repos |
| `github_pull_request` | open PR numbers | `repo_param` — prior argument holding the repo (required when the URL has a repo placeholder); `org` when the repo argument is a short name under a fixed org |
| `github_issue` | open issue numbers | same as `github_pull_request` |

When `complete.<param>` is absent, the CLI falls back to legacy heuristics (parameter names like `repo`, `pr_number`, `issue_number`, plus URL-based org inference) so older bookmarks keep working.

Example (from `bunnify.json.example`):

```json
"repoh": {
  "description": "the-hcma GitHub repo (Usage: repoh <repo>)",
  "url": "https://github.com/the-hcma/#{repo}",
  "complete": {
    "repo": { "kind": "github_repo", "org": "the-hcma" }
  }
},
"pr": {
  "description": "GitHub Pull Request (Usage: pr <org/repo> <pr_number>)",
  "url": "https://github.com/#{repo}/pull/#{pr_number}",
  "complete": {
    "pr_number": { "kind": "github_pull_request", "repo_param": "repo" },
    "repo": { "kind": "github_repo" }
  }
}
```

GitHub-backed completion needs auth **and** a way to talk to GitHub:

- Prefer `GITHUB_TOKEN` or `GH_TOKEN` in the environment, **or**
- install the GitHub CLI (`gh`) and run `gh auth login` (`brew install gh` on macOS/Linux with Homebrew).

The interactive CLI and Spotty Bunny surface this when `gh` is missing. On macOS, **admin** users with Homebrew are offered an in-app / REPL confirm to run `brew install gh` and then verify the binary. Without a token, `github_repo` / `github_pull_request` / `github_issue` completions stay empty (fail-soft). Spotty Bunny’s LaunchAgent PATH includes Homebrew and `~/.local/bin` so a typical install is found after setup. Results are cached under `~/scratch/bunnify/github-completions.json`.

### Shell Tab completion

For bash/fish/zsh wrappers, emit candidates for the parameter currently being typed:

```bash
bunnify --complete-param repoh --prefix bun
# → one candidate per line (bunnify, domesti-bot, …)

bunnify --complete-param pr the-hcma/bunnify --prefix 1
# → open PR numbers starting with 1
```

Positional arguments after `--complete-param KEY` are already-filled parameters; `--prefix` filters the next parameter's candidates.

## Bookmark examples

Shipped example (`bunnify.json.example`, bundled into installed wheels as `app/data/bookmarks.example.json`) includes GitHub shortcuts with `complete` markers (org-scoped repos, PRs, issues, and merge queue links). Copy or merge into your personal file when upgrading an existing install:

```bash
cp bunnify.json.example ~/.config/bunnify/bookmarks.json
# or merge selected keys / complete blocks into an existing bookmarks.json
```
