---
name: deploy-mobile-apps
description: "Use when deploying explicitly selected mobile apps, including Pocket Manage, GO Measure, Customer, and Kiosk, or checking Codemagic build and publishing status for a saved release batch."
disable-model-invocation: true
---

# Deploy apps

Coordinate explicitly selected apps through one shared release workflow. Read
[references/apps.json](references/apps.json) for repository identities and each
app's staging and production check names. Read the selected repositories'
instructions, publishing runbooks, and CI configuration for readiness and
destinations. Inspection and parity checks authorize read-only work.

## Select apps and prepare

Every preflight requires `--app <key>`. Repeat the flag for every requested app.
If the request does not identify the apps, ask which apps to deploy before
running preflight. Selection stays saved in the batch for prepare, release, and
status. There is no implicit all-app or Pocket-only batch.

| App | Selection key |
| --- | --- |
| Pocket Manage | `pocket-manage` |
| Pocket Manage Installers | `installers` |
| Pocket Manage Partner | `partner` |
| GO Measure | `go-measure` |
| e-manage\|ONE Customer | `customer` |
| e-manage\|ONE Kiosk | `kiosk` |

Run from the skill directory. GO Measure uses the same commands and approval
boundary as the other apps:

```bash
python3 scripts/mobile_release.py preflight --app go-measure --json
python3 scripts/mobile_release.py prepare --batch <batch-id> --json
```

For multiple apps, select each explicitly, for example:

```bash
python3 scripts/mobile_release.py preflight --app pocket-manage --app installers --app partner --app customer --app kiosk --json
```

Use `--repository <path>` with one selected app to inspect a particular checkout
or task worktree. Its origin and effective push destination must match the
configured app. Otherwise, preflight discovers the selected repositories under
the configured workspace root. Report the partial-batch warning before preparing
fewer than all inventoried apps.

`prepare` updates the packages pointer on `dev`, publishes that prepared source
to staging, and promotes staging to release. It fast-forwards staging when
possible. When staging has only extra promotion history, it creates a normal
merge that preserves that history and requires the resulting files to equal the
prepared dev source. An app with `staging_fast_forward_only`, such as Customer or Kiosk,
stops on any divergence instead; investigate the direct push to staging. Separate
staging content, conflicting changes, or moved source/target refs stop
preparation. No force push is used.

The staging push starts each app's configured testing workflows. GO Measure uses
Play internal testing, external TestFlight, and Firebase staging; report the check
names and destinations from the app's inventory and publishing runbook. When an
app tracks `pubspec.lock`, the packages bump runs `flutter pub get` and commits
the refreshed lockfile, so `flutter` must be on `PATH`.

Preflight validates Release Please and both staging/production workflows in the
incoming dev source. The current release branch is snapshotted for promotion
checks; it need not already contain the new publishing configuration. Staging
must exist, its protection rules and webhooks must be ready, and the deployment
worktree directory must be ignored. A dry run does not publish or prove store
readiness.

Add `--staging-only` to stop once staging carries the prepared commit, so a
TestFlight build proves the change before any of it reaches `release`:

```bash
python3 scripts/mobile_release.py prepare --batch <batch-id> --staging-only --json
```

That rests at `staging-complete` and reports the staging builds. Resume the same
batch with a plain `prepare` to promote it; the submodule bump is not repeated.
Resumed `prepare` refreshes the checks and diagnosis for each saved staging SHA
before promotion. A failed staging check blocks promotion. `release` includes
fresh staging and production build feedback in its report.
Prefer `--staging-only` whenever the batch carries a change no store build has
exercised yet.

Promotion and release merges carry administrator privileges, because the `release`
branch requires an approving review that the release account cannot give its own pull
request. The matched head commit bounds each approved merge.

Stop when the state is `awaiting-approval`. Print one summary with these fields for
every selected app: app, proposed version, Release Please PR number and URL, checks,
head SHA, staging head SHA, submodule SHA, and result or skip reason. Also print the batch ID, state,
branch flow `dev → staging → release`, warnings, preserved worktree paths, and next command.

An app skipped for `no releasable changes` carries `unreleased_commits`: the commits
this batch promoted that produced no version. List them under that app and ask the
user to approve the skip. A commit describing user-visible work is a `feat` or a `fix`
typed as something else, and the fix is a corrected commit, not an approved skip.

Ask for one explicit confirmation of that batch. Confirmation covers only the shown
PR numbers, versions, head SHAs, and approved skips. Do not run `release` in the same response that
asks for confirmation.

After the user confirms, run exactly:

```bash
python3 scripts/mobile_release.py release --batch <batch-id> --json
```

Release verifies the GitHub release and takes one Codemagic snapshot per app.
Report each observed workflow, its state and build URL, and which expected
workflows are still unobserved. Some production workflows stage rather than
publish. Customer's tag builds target a Play draft, App Store review with manual
release, and a Firebase Hosting preview channel, which a person publishes in the
window described by its `docs/release-window.md`. A green build shows none of
these. Report a platform as staged only with evidence of its destination: the
App Store Connect publishing task for iOS, the Play upload in the build log for
Android, and the `release-candidate` channel deploy in the build log for web.
Otherwise report it as unverified. Use read-only status for follow-up.

## Quick reference

| State or event | Response |
| --- | --- |
| codemagic.yaml rejected in preflight | Report the named keys and fix them before pushing. Codemagic requires a non-empty string, int, float or bool; a rejected configuration starts no build and reports no failure. |
| `staging-complete` | Report each staging check and any diagnosis, then pause for the human to judge the TestFlight build. |
| Staging build failed | Name the failing step and its log tail from `staging_diagnosis`. Fix the cause and stage again; never promote a red staging build. |
| Workflow unobserved | Rerun `status`. A newly triggered build can be visible in Codemagic before GitHub registers a check. A build labeled commit unverified is a candidate until Codemagic reports its SHA. |
| No Codemagic application matched | Verify the token can see the app and that its Codemagic repository URL matches the selected GitHub repository. |
| Git authentication failed | Load the intended SSH key with `ssh-add <key-path>` and retry, or verify the account with `gh auth status --hostname github.com` and explicitly opt into `--git-auth gh`. Promotion and release merges use admin privileges. |
| `awaiting-approval` | Show the complete batch summary and pause. |
| Approval snapshot changed | Refuse the changed Release Please head, show the refreshed summary, and request new confirmation. |
| App skipped | Keep it in the summary with its recorded reason. Never merge it. |
| `no releasable changes` | Show `unreleased_commits` and get the skip approved before `release`. |
| `partial-release` | Name merged and remaining apps, then resume the same batch with `release` only after reporting the failure. |
| No build observed | Report `released-builds-unverified`, tag and commit URLs, and the unobserved workflows. Resume observation with `status`. |
| Staging promotion history | Preserve it with a normal promotion merge whose tree equals prepared dev. Report the actual staging SHA. For a fast-forward-only app, stop and investigate the direct push. |
| Separate staging content or moved refs | Stop and report the saved failure, receipt, preserved worktree, and safe next command. Inspect before resuming; never reset or force-push staging. |
| Missing `staging` | Report the missing prerequisite and saved resume command. Land staging CI and configure the branch, protection rules, and webhooks before retrying. |
| Preserved worktree | Report its path and leave it untouched. |

## Codemagic feedback

Take a read-only snapshot for any saved batch, including one already marked
`released`:

```bash
python3 scripts/mobile_release.py status --batch <batch-id> --json
```

When the user asks to follow builds, start a watch. Read and report its first
snapshot as soon as it prints, then report failures and publishing changes as
they appear:

```bash
python3 scripts/mobile_release.py status --batch <batch-id> --watch --json
```

The watch emits one JSON line immediately and another on each change. It
checks every five seconds after each read and stops when all watched
workflows and any observed Apple distribution tasks are terminal. It watches
the tagged commit for released apps and the staging SHA for the rest. Stop
with Ctrl+C if an expected workflow never appears or the user asks to stop.

Codemagic is the primary source for build URLs, queue state, active steps,
failed steps, and short log tails. The newest matching attempt for each
workflow is selected by exact repository, branch or tag, and commit. When
Codemagic data is unavailable, GitHub check results are labeled as commit
checks. They can establish GitHub's outcome for the commit. Read Codemagic
for publishing and ref-specific evidence. The token comes from
`CODEMAGIC_API_TOKEN` or the login keychain entry of the same name.

Read `staging_checks` and `staging_diagnosis` for staging. Read
`codemagic_checks` and `codemagic_diagnosis` for production. Also report
`publishing` task states and their errors. A finished iOS build can still
have a pending or failed App Store Connect distribution task. An isolated
failed step on a finished build can be allowed by the workflow.

## Recovery

On a command failure, report the completed actions, saved batch state,
warnings, and printed resume command. Use `status` for fresh observations
without changing the saved batch or remote state.
Staging publication saves its candidate and previous target before pushing. If a
push response is lost, reconcile that receipt and observe the saved candidate;
do not create another promotion just to obtain a publishing response.

For SSH authentication failures such as `Permission denied (publickey)`, the error
includes recovery advice even when preflight has not saved a batch. Load the
intended SSH key, or check `gh auth status --hostname github.com` and use:

```bash
python3 scripts/mobile_release.py preflight --app go-measure --git-auth gh --json
python3 scripts/mobile_release.py prepare --batch <batch-id> --git-auth gh --json
```

Repeat `--git-auth gh` on each command that needs it, including `release` or
`status`. It routes `git@github.com:` remotes over HTTPS and resets the GitHub
credential helper to `gh auth git-credential` through environment-only git config.
Existing environment config is preserved. The flag applies only to the script's
git subprocesses and their children; it changes no saved git configuration.
The gh account may differ from the SSH identity, so verify it before opting in.
Without the flag, git uses the current authentication configuration.

## Common mistakes

- Treating one confirmation as approval for a changed PR head or a new batch.
- Omitting skipped apps, preserved worktrees, or checks that already failed.
- Running `prepare` or `release` while merely explaining the process.
- Omitting the tag, GitHub release, or expected workflows still unobserved.
- Reporting a successful iOS build as successful App Store Connect distribution
  before reading the publishing task.

## Add an app

Read [references/inventory.md](references/inventory.md) when adding a repository
or changing app metadata. All inventoried apps reuse this workflow. Run the
Python regression suite from the repository root, validate this skill, and
check its links before installing changes.
