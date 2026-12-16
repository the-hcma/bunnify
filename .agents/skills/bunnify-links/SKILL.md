---
name: bunnify-links
description: Use when a link click does not open in the right browser profile, when adding or checking a `url_rules` entry, when building, repairing or removing the macOS "Bunnify Links" app, or before showing the user a link that belongs to a specific browser profile. Triggers on "Bunnify Links", "default browser", "url_rules", "bunnify route", "spotty-bunny links", "wrong profile".
metadata:
  scope: macOS
---

# Bunnify Links

`~/Applications/Bunnify Links.app` is a small AppleScript app that claims `http` and `https` and runs `bunnify route <url>` for each clicked link, so `[[url_rules]]` in `config.toml` pick the browser profile. Full reference: [docs/CONFIG.md](../../../docs/CONFIG.md), section "macOS: routing every clicked link (the Bunnify Links app)".

## Facts that decide most problems

- Choosing it as the default browser is manual: System Settings → Desktop & Dock → Default web browser → Bunnify Links. Nothing in bunnify can do that step.
- The app bakes in one absolute path to `bunnify`. If that path disappears, or the release it points at has no `route` command, every click fails. The installer refuses to build against a `bunnify` without `route` and leaves the existing app unchanged.
- The app has no Full Disk Access, so it cannot read the browser's profile list. It resolves profile names, and the account emails signed in to them, from `browser-profiles-<id>.json` files in the data directory, refreshed only by terminal runs (`bunnify route`, a browser-pinned shortcut, `spotty-bunny links install`, `spotty-bunny install`, `spotty-bunny upgrade`). `bunnify browsers` does not refresh them.
- It carries the `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `BUNNIFY_DATA_DIR` and `BUNNIFY_HOST` values from install time. Reinstall after changing them.
- Errors are appended to `~/Library/Logs/bunnify-links.log` and shown as a notification.
- With no `default_browser` and no matching rule, a link opens nothing. Set one with `bunnify browsers default`.

## Diagnosing a click that did nothing or opened the wrong profile

1. `spotty-bunny links status`: is it installed, current, and the default browser? It also checks the baked `bunnify` (exists, executable, has `route`): a `broken` line with a `problem:` explanation and exit code 1 means every click fails.
2. `tail ~/Library/Logs/bunnify-links.log`: the app's own error.
3. `bunnify route --dry-run <url>` from a terminal: the URL and the browser and profile it would open (it does not name the matching rule or say whether the default browser was used; to trace a match, read the `[[url_rules]]` in order, first match wins). Never run it without `--dry-run` just to test; that opens the link.
4. A profile name the app reports as unknown has two possible causes. First check the exact spelling of the name in the rule and which browser it selects. A pin may also be the account email signed in to the profile. Only if the profile is new, was renamed, or its account signed in or out since the last terminal run, or the cache was saved by an older Bunnify (no account emails), is the cache stale: then run `spotty-bunny links install` from a terminal to refresh it. Reinstalling does not fix a misspelled rule.
5. Rebuild with `spotty-bunny links install`. Remove with `spotty-bunny links uninstall`: when Bunnify Links is the default browser it first asks macOS to switch the default back to Safari (the person must confirm macOS's prompt), and only if it says the switch did not happen is a browser to be picked in System Settings.

## Adding a rule

Add a `[[url_rules]]` entry to `config.toml` (see "Routing links with `url_rules`" in docs/CONFIG.md), then confirm it with `bunnify route --dry-run <url>`. No reinstall is needed: the app reads the config on every click.

## Showing links to the user

A plain link printed in chat opens in whichever browser the system default is. When Bunnify Links is the default and a rule covers the URL, it can land in the right profile, but a rule that names only a browser (no profile, and no `default_browser_profile`) opens that browser's last-used profile. For a profile-specific URL, confirm the intended browser and profile with `bunnify route --dry-run <url>` before relying on the plain link; otherwise give the user the matching bunnify shortcut as well, and say which profile the plain link needs.
