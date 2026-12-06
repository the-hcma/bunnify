# Releasing bunnify

Releases are automated with [Release Please](https://github.com/googleapis/release-please) and PyPI trusted publishing. Do not edit the package version or create release tags manually.

## Release flow

1. Merge changes to `main` using [Conventional Commits](https://www.conventionalcommits.org/). `feat:` creates a minor release, `fix:` creates a patch release, and a breaking change creates a major release.
2. Release Please opens or updates its release PR with the next version, `CHANGELOG.md`, `pyproject.toml`, and `uv.lock`.
3. Review and merge the release PR.
4. Release Please creates the version tag and GitHub release.
5. The release workflow builds the wheel and source distribution, publishes them to PyPI with OpenID Connect (OIDC), and verifies the installed commands.

Release Please scans every commit since the previous tag. Keep squash commit subjects conventional, and configure GitHub's `squash_merge_commit_message` setting as `BLANK` so repeated PR-body commit lines do not become duplicate changelog entries.

## Forcing a version

Release Please opens no release when only non-releasable commits, such as `chore:`, have landed since the last tag (check `git log` since the tag before forcing anything), and a `Release-As:` commit footer does not survive this repository's squash merges. To cut a release anyway, add `"release-as": "X.Y.Z"` to the package entry in `release-please-config.json` in a PR whose title is a `fix:`, and merge it.

The setting is temporary and the cleanup is required: once the release PR has merged and the `bunnify-vX.Y.Z` tag exists, remove the `release-as` line in a `chore:` PR. The config is read on every Release Please run, so a leftover setting makes the next release target the same version, which PyPI rejects. Do not remove it earlier, because the release PR still needs it.

## Trusted publisher setup

An operator must configure both services before the first publish:

1. In GitHub repository settings, create an environment named `pypi`. Environment protection rules or required reviewers may be added if desired.
2. On PyPI, configure a trusted publisher for project `bunnify` with:
   - Owner: `the-hcma`
   - Repository: `bunnify`
   - Workflow: `release-please.yml`
   - Environment: `pypi`
3. If the PyPI project does not exist yet, create a pending trusted publisher from the PyPI account's publishing settings.

No PyPI API token or repository secret is needed. The workflow's `id-token: write` permission and the protected `pypi` environment provide the short-lived publishing credential.

## Install a published release

Use `pipx` for an isolated application install:

```bash
pipx install bunnify
bunnify --version
bunnify-server --help
```

To move to a newer PyPI release, prefer:

```bash
bunnify upgrade
```

That prints the version/commit you are running from and the pipx app you upgraded to. Bare `pipx upgrade bunnify` also works but does not compare builds. On macOS, `bunnify upgrade` refreshes installed server and Spotty Bunny LaunchAgents when their plists are present. Normally the refresh runs in the upgraded `bunnify` (a fresh process, through a hidden `--refresh-agents` option, which also runs the post-upgrade version check), not in the process that ran the upgrade, so a release that adds an import does not crash it with half-old, half-new modules. It falls back to refreshing in the running process when there is no upgraded binary or that binary predates the option, and the Spotty Bunny overlay's own upgrade still refreshes its plist in-process.

For runtime configuration and server setup, see [Configuration](CONFIG.md) and [Local and remote setup](LOCAL.md).
