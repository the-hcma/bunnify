"""Route a link to a browser and profile using ``[[url_rules]]`` in ``config.toml``.

``bunnify route <url>`` opens one web link in the Edge/Chrome profile the first
matching rule names. Rules live in the per-user ``config.toml`` (profile names
differ per machine, so they are never in the shared bookmarks)::

    [[url_rules]]
    match = "github.com/brk-tech-*"
    browser = "edge"
    profile = "hcma @ BRK Commons"

``match`` is a case-insensitive glob over ``host`` plus ``path`` (no scheme, no
query, no fragment). The first rule that matches wins. A ``[hosts.<name>]``
table that sets its own ``url_rules`` replaces the top-level list as a whole,
the same way a host's default browser replaces the top-level pair.

A link no rule matches opens in the configured default browser/profile. There
is deliberately no further fallback: this command is what a system-wide
"default browser" hands links to, so it must never ask the system which
browser is the default (that would be itself) nor open a link through the
default browser. A rule or default that cannot name a browser is an error and
nothing opens.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from app.browser_default import apply_default_browser, load_default_browser
from app.browser_launch import (
    BrowserLaunchError,
    LaunchPlan,
    launch,
    plan_launch,
    profile_cache_path,
)
from app.browser_spec import BROWSER_APPS, BrowserSpec
from app.config import read_scoped_config_tables
from app.theme import Theme

URL_RULES_KEY = "url_rules"


@dataclass(frozen=True)
class UrlRule:
    """One ``[[url_rules]]`` entry: a glob and the browser/profile it selects."""

    match: str
    spec: BrowserSpec


def load_url_rules(
    *,
    env_path: Path | None = None,
    environ: dict[str, str] | None = None,
) -> list[UrlRule]:
    """The ordered rules that apply to this machine.

    This machine's ``[hosts.<name>]`` table replaces the top-level list when it
    sets ``url_rules`` (an empty list there switches routing off for the host).
    Raises :class:`BrowserLaunchError` for an unreadable ``config.toml`` and for
    any malformed rule, so a typo never silently routes a link elsewhere.
    """
    try:
        scoped = read_scoped_config_tables(
            URL_RULES_KEY, env_path=env_path, environ=environ
        )
    except (ValueError, OSError) as exc:
        raise BrowserLaunchError(f"Cannot read {URL_RULES_KEY}: {exc}") from exc
    tables = scoped.this_host if scoped.this_host is not None else scoped.everywhere
    return [_parse_rule(index, raw) for index, raw in enumerate(tables, start=1)]


def match_url_rule(rules: list[UrlRule], url: str) -> UrlRule | None:
    """The first rule whose glob matches ``url``, or ``None``.

    Raises :class:`BrowserLaunchError` when ``url`` is not an ``http(s)`` link
    with a host, since only web links are routed.
    """
    target = _match_target(url)
    for rule in rules:
        if fnmatch.fnmatchcase(target, rule.match):
            return rule
    return None


def resolve_route(
    url: str,
    *,
    env_path: Path | None = None,
    environ: dict[str, str] | None = None,
) -> BrowserSpec:
    """The complete browser/profile ``url`` must open in; never the system default.

    The default browser is read only when the link needs it, so a mistake in
    ``default_browser`` never stops a link whose rule is already complete (the
    same promise shortcut pins make):

    - a rule naming a browser is used as written, completed from the default
      the usual way (:func:`apply_default_browser`), which a broken default
      does not stop;
    - a rule naming only a profile borrows the browser from ``default_browser``;
    - a link no rule matches opens in the configured default.

    The browser must end up named, or the link is refused.
    """
    rule = match_url_rule(load_url_rules(env_path=env_path, environ=environ), url)
    spec: BrowserSpec | None
    if rule is not None and rule.spec.app is not None:
        spec = apply_default_browser(rule.spec, env_path=env_path, environ=environ)
    else:
        default = load_default_browser(env_path=env_path, environ=environ)
        if rule is None:
            if default is None:
                raise BrowserLaunchError(
                    f"No {URL_RULES_KEY} entry matches {url} and no default "
                    "browser is set; add a rule or set default_browser in "
                    "config.toml (`bunnify browsers default`)"
                )
            spec = default
        elif default is not None and default.app is not None:
            spec = BrowserSpec(app=default.app, profile=rule.spec.profile)
        else:
            spec = rule.spec
    if spec is None or spec.app is None:
        raise BrowserLaunchError(
            f"Cannot route {url}: no browser is named. Set `browser` on the "
            f"{URL_RULES_KEY} entry or default_browser in config.toml; the "
            "system default browser is never used, because it may be this "
            "router itself"
        )
    return spec


def run_route(
    args: list[str],
    *,
    env_path: Path | None = None,
    dry_run: bool = False,
    print_fn: Callable[..., object],
    theme: Theme,
    plan_fn: Callable[[str, BrowserSpec], LaunchPlan] | None = None,
    launch_fn: Callable[[LaunchPlan], None] | None = None,
) -> int:
    """``bunnify route [--dry-run] <url>``: open one link; returns the exit code.

    With ``--dry-run`` the URL goes to stdout and the chosen browser/profile to
    stderr (the same shape as shortcut dry runs), and nothing is launched.
    """
    dry_run = dry_run or "--dry-run" in args
    urls = [arg for arg in args if arg != "--dry-run"]
    if len(urls) != 1:
        print_fn(_USAGE, err=True)
        return 2
    url = urls[0]
    plan_it = plan_fn or (
        lambda link, spec: plan_launch(link, spec, profile_cache=profile_cache_path())
    )
    launch_it = launch_fn or launch
    try:
        spec = resolve_route(url, env_path=env_path)
        plan = plan_it(url, spec)
        if dry_run:
            print_fn(url)
            print_fn(f"{theme.meta('browser:')} {plan.describe()}", err=True)
            return 0
        launch_it(plan)
    except (BrowserLaunchError, ValueError) as exc:
        print_fn(theme.err(f"error: {exc}"), err=True)
        return 1
    print_fn(
        f"{theme.ok('opened')} {theme.url(url)} "
        f"{theme.meta(f'(route: {plan.describe()})')}",
        err=True,
    )
    return 0


_RULE_KEYS = frozenset({"browser", "match", "profile"})
_USAGE = "usage: bunnify route [--dry-run] <url>"


def _match_target(url: str) -> str:
    """The string a rule's glob is matched against: ``host`` plus ``path``."""
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise BrowserLaunchError(f"Only http(s) links can be routed (got {url!r})")
    if "\\" in parts.netloc:
        # A browser reads a backslash as a slash, so it would visit a different
        # host than the one urlsplit reports (`https://evil.test\@github.com/`
        # is evil.test to a browser, github.com here). Matching one host and
        # opening another could put a link in the wrong profile: refuse it.
        raise BrowserLaunchError(
            f"Refusing {url!r}: a backslash in the host part is read differently "
            "by browsers, so the profile it would pick cannot be trusted"
        )
    return f"{parts.hostname}{parts.path}".casefold()


def _parse_rule(index: int, raw: Mapping[str, object]) -> UrlRule:
    where = f"{URL_RULES_KEY} entry {index}"
    unknown = sorted(str(key) for key in set(raw) - _RULE_KEYS)
    if unknown:
        raise BrowserLaunchError(
            f"{where} has unknown key(s) {', '.join(unknown)}; "
            f"allowed: {', '.join(sorted(_RULE_KEYS))}"
        )
    match = raw.get("match")
    if not isinstance(match, str) or not match.strip():
        raise BrowserLaunchError(f"{where} needs a non-empty `match` string")
    if "://" in match:
        raise BrowserLaunchError(
            f"{where}: `match` is a host plus an optional path, without a "
            f"scheme (got {match!r})"
        )
    app = raw.get("browser")
    if app is not None:
        if not isinstance(app, str) or app.strip().lower() not in BROWSER_APPS:
            raise BrowserLaunchError(
                f"{where}: `browser` must be one of {', '.join(BROWSER_APPS)} "
                f"(got {app!r})"
            )
        app = app.strip().lower()
    profile = raw.get("profile")
    if profile is not None and (not isinstance(profile, str) or not profile.strip()):
        raise BrowserLaunchError(f"{where}: `profile` must be a non-empty string")
    if app is None and profile is None:
        raise BrowserLaunchError(f"{where} needs a `browser` and/or a `profile`")
    return UrlRule(
        match=match.strip().casefold(), spec=BrowserSpec(app=app, profile=profile)
    )
