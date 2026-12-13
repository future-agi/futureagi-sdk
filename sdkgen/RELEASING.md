# SDK release automation

## Release boundary

Only changes merged to `main` are eligible for a public SDK release. A person dispatches **Promote dev to main** from `main` to prepare a promotion PR; nothing approves or auto-merges it. Merge promotions with a merge commit to preserve Conventional Commit history. After a release, bring main's version commits back to dev before the next promotion; the existing up-to-date protection remains enabled.

Once both **CI** and **E2E** succeed on the current `main` push:

1. `release-please.yml` uses the release app to create or update a version PR.
2. `release_guard.py` verifies the app author, same-repository release branch, up-to-date main base, exact head, complete diff, and version-only changes. The workflow does not approve or merge the PR.
3. A person reviews, approves and merges the version PR. Required **CI Pass** and **E2E Tests Pass** still gate merging; no admin bypass is used.
4. After the version commit lands on main and its own main-push checks succeed, release-please creates the package tags and GitHub releases.
5. The workflow sends a `repository_dispatch` event to `publish.yml` on main for each new tag. This avoids reusable-workflow identity differences between PyPI and npm. Publication independently resolves a real tag, verifies main ancestry, and waits up to 65 minutes for its exact commit's main-push checks if main advanced during release preparation. Failed checks stop publication; passing checks allow building that immutable commit.
6. PyPI and npm exchange the GitHub Actions OIDC identity for short-lived publisher credentials. The published version is reinstalled from its registry and smoke-tested.

`feat`, `fix`, `perf`, and breaking conventional commits drive version changes according to release-please's package strategy. Documentation-only or CI-only changes need not create a package version. Python and TypeScript version independently.

## One-time setup

Configuration does not publish a version. Do not dispatch publication merely to test credentials.

### GitHub

- Install the existing `futureagi-release-bot` app on **future-agi/futureagi-sdk**, with Contents and Pull requests write access. Do not create a broad personal access token.
- Set repository variable `RELEASE_BOT_APP_ID` to the app ID. A secret of the same name is also supported for compatibility.
- Set repository secret `RELEASE_BOT_PRIVATE_KEY` from the app's private-key file. Never commit it or paste it into a PR/log. An existing selected-repository organization secret may be shared instead.
- Create environment **release-bot**, allowing deployments only from branch **main**, with no required reviewers. The release, promotion and docs-dispatch jobs read the release app key only inside it. Keep `RELEASE_BOT_PRIVATE_KEY` (and `RELEASE_BOT_APP_ID`, if stored as a secret) as environment secrets there, and remove the repository-level and organization-level copies once these workflows are on main.
- Keep **Allow GitHub Actions to create and approve pull requests** off and default workflow permissions read-only. No release job requests `pull-requests: write`. The guard refuses human PRs, forks, dev promotions, code/workflow edits, unexpected paths, file deletions, inconsistent version bumps, stale bases, and changed heads.
- Keep `CI Pass` and `E2E Tests Pass` required on dev/main. Keep the organization's review rule and stale-review dismissal. Do not exempt the release app from required checks.
- Create environments **pypi** and **npm**, allowing deployments only from branch **main**. No per-release environment approval is needed because main is the reviewed boundary and the publish guard verifies the tagged commit. Do not allow arbitrary branches or tags to use these environments.

### PyPI — `futureagi`

In the existing project's Publishing settings, add this GitHub trusted publisher:

| Field | Value |
|---|---|
| Owner | `future-agi` |
| Repository | `futureagi-sdk` |
| Workflow filename | `publish.yml` |
| Environment | `pypi` |

No PyPI API token is used. See [PyPI trusted-publisher setup](https://docs.pypi.org/trusted-publishers/adding-a-publisher/).

### npm — `@future-agi/sdk`

In the existing package's trusted-publisher settings:

| Field | Value |
|---|---|
| Owner | `future-agi` |
| Repository | `futureagi-sdk` |
| Workflow filename | `publish.yml` |
| Environment | `npm` |
| Allowed action | Direct `npm publish` |

The workflow uses Node 24 and npm 11.6.2 (trusted publishing requires npm >=11.5.1). It does not use `NPM_TOKEN`. Package ownership, repository metadata, and publisher identity must agree with the repository publishing the package. See [npm trusted publishing](https://docs.npmjs.com/trusted-publishers).

## Downstream: the docs reference

The chain **backend contract → SDK → docs** has three links, each owned by the repository it runs in:

1. **future-agi `sdk-sync.yml`** (on a backend `vX.Y.Z` release): refreshes `sdkgen/contracts/swagger.json` from that release's OpenAPI, pins `sdkgen/contracts/BACKEND_VERSION`, runs `python sdkgen/generate.py` and opens one PR on `dev`. Because `generate.py` writes the Python client, the TypeScript client **and** `docs/sdk-reference/` from the same pinned contract, that PR carries all three; the **Generated code is current** check fails if any of them drifts. The catalog is the allowlist: an endpoint without a catalog entry never becomes a method or a page. An endpoint the backend removed or moved while the catalog still lists it stops `sync_contract.py` with the operations named: a breaking change needs a person to retire or remap the entry, never a silent sync.
2. **This repository**: `dev → main` stays a reviewed promotion; `release-please.yml` and `publish.yml` version and publish exactly as described above. Two `repository_dispatch` events go to **future-agi/docs** (`sdk-release`): `stage: candidate` with the version PR's head when release-please prepares a release, and `stage: released` from `publish.yml` after a package is on its registry and the reinstall smoke test passed. Both steps are `continue-on-error`: a docs hiccup never blocks a release. The release app must be installed on `future-agi/docs` (it is: the backend's changelog dispatch uses it).
3. **future-agi/docs `sdk-reference-sync.yml`**: checks out `docs/sdk-reference` at the dispatched commit, copies it into `src/pages/docs/sdk/reference`, and opens **one PR per Python/TypeScript version pair** (`sdk-reference/python-vX-typescript-vY`); a retry or the candidate→released transition updates that PR instead of opening another, and a no-op diff opens nothing. The PR leaves draft only when `futureagi==X` is on PyPI **and** `@future-agi/sdk@Y` is on npm, checked by the docs side itself, so the docs never describe an SDK users cannot install. A weekly schedule syncs the newest published release in case a dispatch was missed, and `workflow_dispatch` with any ref opens a clearly labelled preview draft.

Backend-side compatibility runs in the monorepo's `e2e-ci.yml`: every backend PR and `dev`/`main` push boots the stack and runs this repository's live suites (`python/tests/platform`, `src/platform/__tests__/live.test.ts`) at a resolved SDK commit, so a backend change that breaks the SDKs fails there first. SDK PRs test against the pinned backend release in `e2e.yml`.

## Version PR guard scope

Only this same-repository branch is eligible: `release-please--branches--main`, opened by the configured release app and targeting `main`.

Allowed changes:

- `.release-please-manifest.json`: the existing two package entries, stable one-step semantic version bumps only.
- `python/pyproject.toml`: only its package-version declaration.
- `python/fi/__init__.py`: only its `__version__` declaration.
- `typescript/futureagi/package.json`: only its `version` property.
- `typescript/futureagi/package-lock.json`: only the top-level `version` and `packages[""].version`, matching the manifest. Dependency versions, constraints, integrity hashes, resolved URLs, scripts, and all other lockfile content must remain unchanged.
- No `CHANGELOG.md`: `release-please-config.json` sets `skip-changelog`, release notes live in each GitHub Release, and the guard refuses a version PR that writes any `CHANGELOG.md`.

The guard refuses application code, dependency updates, scripts, workflow edits, renamed/deleted files, and new packages. A changed version must match all of that package's version files. The guard validates one exact head; a person approves and merges the version PR.

The generator/transport SDK tests are separate from these release-authorization tests. `CI Pass` depends on both.

## Recovery

- **No release PR:** inspect `release-please` and the main CI/E2E runs. Missing bot credentials fail clearly. An old workflow event, a failing/running main suite, or a newer main commit skips release preparation until the relevant successful completion event.
- **Version PR rejected by the guard:** read the failure; do not override it. A release requiring a source or dependency change belongs in a normally reviewed PR. After an authorized guard fix reaches main and its checks pass, the next run also discovers an unchanged existing bot version PR (not only `prs_created` outputs). It validates that PR before any update, brings the bot branch up to date through GitHub's expected-head update API, and validates the updated diff again. A person then approves and merges it. Conflicts, changed heads, newer main commits, and unexpected code fail closed. A manually dispatched retry on main uses the same path.
- **Required check pending:** fix the check/ref alignment. Do not disable required checks or add a bypass.
- **Registry upload fails:** fix the registry trusted publisher and dispatch **Publish** on **main**, supplying the existing exact tag (`python-vX.Y.Z` or `typescript-vX.Y.Z`). The guard still verifies ancestry and checks. Existing registry versions are not overwritten.
- **Release creation succeeded but the caller was interrupted:** retry **Publish** with that tag; release-please may correctly report no new release on its own rerun.
- **Post-publish smoke fails:** the version may already be public. Do not delete/reuse it; investigate and ship a normally versioned fix.

## Validation without publishing

Run authorization unit tests and workflow lint in GitHub Actions, GCP staging, or E2B. No local app/test stack and no live registry writes are required.

```sh
python -m unittest discover -s .github/scripts -p 'test_*.py' -v
actionlint .github/workflows/*.yml
```

The guard tests use synthetic API responses and assert that invalid author/branch/diff/version/check states cannot pass the guard. `test_release_workflows.py` checks the release workflows themselves: every action pinned to a full commit SHA, no automatic approval or merge of the version PR, dispatch-only promotion, publication through the `sdk-release-publish` dispatch, and the `release-bot` environment on every job that mints the release app token. Actual registry OIDC authorization can be confirmed only once the owner has configured the publishers and a real release is intentionally made. A dry run is not a claim of successful publication.
