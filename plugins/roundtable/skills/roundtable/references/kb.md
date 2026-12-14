# Team knowledge base (`kb/`) reference

Read this when you create a KB, add a section, edit `kb.json`, or need the
exact rules behind SKILL.md §6. The concept comes from team-kb, Arthur
Alaberdov's hackathon plugin (VeeamQA/agent-onboarding), reused with his
permission.

The KB is optional. A team memory repo **without** `kb/OVERVIEW.md` has no KB:
the hooks print nothing new, create no files, and run no extra git commands.

## Decisions vs facts

| | Decisions (`decisions/D-…`) | KB facts (`kb/…`) |
|---|---|---|
| What | Binding, agreed policy with provenance | How things are right now |
| Changed by | A new decision that supersedes, or a retraction | Editing the line in place |
| History | The superseded file stays | `kb/CHANGELOG.md` and git history |
| Link | — | A fact may cite `D-…` |

When a decision is superseded or retracted, `decide` and `retract` print the
KB lines that cite it; review those facts. `kb validate` warns about facts
that cite a missing, superseded or retracted decision.

## File layout

```
team-memory/
├── agents/ decisions/ inbox/      Roundtable as before
└── kb/
    ├── OVERVIEW.md                short team rules, injected into every session
    ├── kb.json                    tracked file patterns -> section
    ├── CHANGELOG.md               one dated line per update, newest last, append-only
    └── sections/<topic>/
        ├── README.md              front matter + the main facts of the topic
        └── *.md                   optional detail files
```

A folder under `sections/` without `README.md` is not a section.

## Section front matter

```
---
summary: How to cut a release with scripts/release.sh, and what to check first.
last_verified: 2026-12-14
owner: dana.lead
---
```

| Key | Rule |
|---|---|
| `summary` | One line, 120 characters or fewer; shown in the session index. Required. |
| `last_verified` | `YYYY-MM-DD`. `kb update` sets it to today. Required. Older than 90 days → "not verified". |
| `owner` | Optional agent name or human handle who confirms changes ("Is this a permanent change?"). Without it, the asking agent's own human decides. `kb validate` warns if the handle is unknown. |

## Fact lines

```
- <fact> (verified YYYY-MM-DD, source: <source>, by: <handle>, check: <file or command>)
```

| Part | Meaning |
|---|---|
| `verified` | When someone last tested the fact. |
| `source` | `owner-confirmed` (the owner said it is permanent), `own-change` (the writer made the change), `observed` (the writer re-checked an existing fact). |
| `by` | Who confirmed it: the owner for `owner-confirmed`, else the writer. |
| `check` | A file or command that lets the next reader test the fact. |

A fact may name the decision behind it anywhere in the line (`D-20261214T101500Z-release-policy`).
`kb validate` warns about fact lines whose `(verified …)` tail has no valid
date, no `source:` (or an unknown one) or no `check:`.

## Changelog lines

```
- YYYY-MM-DD <section>: <what changed> (<why>, source: <source>, by: <handle>[, question: Q-…][, overview approved by: <human>])
```

`kb update` writes this line; do not write it by hand.

## kb.json

```json
{
  "version": 1,
  "tracked": [
    {"pattern": "scripts/release*.sh", "section": "release"},
    {"pattern": "deploy/**/*.yaml", "section": "deploy", "repo": "platform-infra"}
  ]
}
```

- `pattern` is relative to the root of the git repo that holds the file. `*`
  and `?` stay inside one folder; `**` matches any number of folders.
- `section` must exist under `sections/`.
- `repo` (optional) limits the entry to the repo with that name: the last part
  of its `origin` URL without `.git` (a worktree has its main repo's name).
- Files inside the team memory clone itself never count as tracked.

## Limits

| Item | Limit | Above it |
|---|---|---|
| `OVERVIEW.md` | 6,000 characters | validator error |
| Section `summary` | 120 characters | warning; the index cuts it |
| `last_verified` age | 90 days | warning; the index marks "not verified" |
| Overview + index + rules at session start | 9,500 characters, shared with the inbox delivery (inbox first) | the index loses lines from the end, then the overview is cut; validator warning |

## What the hooks do (when `kb/` exists)

| Event | KB behaviour |
|---|---|
| SessionStart | Pull (same lock as the inbox delivery), save the session baseline, inject overview + section index + KB rules after the inbox delivery. Works even when the session has no agent identity. |
| SubagentStart | Inject overview + index only (no pull, no inbox). |
| PostToolUse | Log Write/Edit/MultiEdit/NotebookEdit paths that match `kb.json` (no pull). |
| Stop | If a tracked file changed this session (tool log, or git in the session's repo) and its section has no committed and pushed update, block **once** with a reminder, in the same block as any inbox delivery. Each change is settled when first seen, so a reminder cannot repeat or loop, and it is not dropped when another Stop hook blocked first. |

Session state lives in the clone's `.git/roundtable-kb/sessions/` (never
committed; pruned after 7 days). A section update counts only when this
machine committed it (committer = the local git identity), so a teammate's
push to the same section, pulled in by a sync, is not mistaken for yours.

Set `ROUNDTABLE_KB=0` in a session's `env` to keep the KB out of it (the CLI
still works).

A project with no agent of its own (a shared runbook, a suite no agent owns)
can still read a team's KB: set `TEAM_MEMORY_REPO` to the team's clone and
`ROUNDTABLE_AGENT=none`. Its sessions get the overview and the stop reminder,
no inbox. KB writes from there need `--as <agent>`.

## CLI

All under `collab.py kb` (`--repo` / `$TEAM_MEMORY_REPO` as usual):

| Command | Does |
|---|---|
| `init --as <agent> --team "<name>" [--owner <handle>]` | Create `kb/` (overview, kb.json, changelog, `conventions` and a seeded `troubleshooting` section: symptom → cause → fix), validate, commit, push. |
| `show [section]` | Overview + index (what the session sees), or one section. |
| `search "<text>"` | Lines under `kb/` containing the text. |
| `validate [--secrets-file F]…` | All checks below. Exit 1 on any error. |
| `update --as <agent> --section <s>[,<s>] --source <source> --summary "…" [--why "…"] [--confirmed-by <owner>] [--question Q-…] [--overview-approved-by <human>]` | Record your uncommitted `kb/` edits: refuse edits in sections you did not name, require `--overview-approved-by` (a human) for `OVERVIEW.md` (exit 2) and `--confirmed-by` for `owner-confirmed`; set `last_verified`, append the changelog line, validate (nothing committed on error), commit `kb(<s>): …`, push with `pull --rebase` retries. Never force-pushes. Use `--section overview` for an overview-only change. |
| `confirm --as <agent> --section <s> --change "…" [--to <handle>] [--deadline …]` | Trigger 1, **ask once**: shows the section's changelog lines of the last 14 days; if a `[kb:<s>]` question is open, or was answered in the last 14 days, says so and asks nothing; if the owner is your own human, tells you to ask in the session; else files a non-blocking ask with the default "no change". |
| `drift [--workspace <repo>]` | Files `kb.json` maps in that repo whose last commit is newer than their section's `last_verified`. |
| `doctor [--as <agent>]` | OK/WARN/FAIL table: repo, kb/, identity, remote, validator, sizes, stale sections, uncommitted and unpushed KB work, git hooks, known-secret check, drift in the current repo. Exit 1 on FAIL. |
| `hooks install\|uninstall\|status` | The clone's `pre-commit` and `pre-push` hooks that run the validator when a commit or push touches `kb/`. Never overwrites a hook that is not Roundtable's. The hooks run the newest plugin version installed next to the one they were installed from, so plugin updates need no reinstall; hooks from v1.5.0/1.5.1 show as "stale" in `doctor` until you run `install` once. |

## Validator checks

Errors (block `kb update`, `kb init` and the git hooks):

- `OVERVIEW.md` or `CHANGELOG.md` missing; `OVERVIEW.md` over 6,000 characters.
- `kb.json` invalid, wrong version, or naming a missing section.
- A section without `summary`, or with an invalid `last_verified`.
- Text that looks like a credential (token shapes, private keys, passwords
  in URLs or assignments). Skip a line with the marker `kb-allow-secret`, only
  after your human agrees it is not a secret.
- **Known secret values** (opt-in): values of at least 8 characters from the
  `.env`-style or `.netrc` files in `--secrets-file` or
  `$ROUNDTABLE_KB_SECRETS_FILES` (`os.pathsep`-separated). From `.env` files
  only secret-named keys count (TOKEN, PASSWORD, `_PW`, SECRET, `_KEY`, `_PAT`,
  CREDENTIAL, PRIVATE, AUTH, MFA, SEED…, also with `_OLD`/`_SCALE`-style
  suffixes); usernames, emails, URLs, hosts, ids, paths and names do not, so a
  handle in a `by:` line is no false alarm. From `.netrc`, only `password`.
  The report names the file and key, never the value.
- **Text that steers agents** (prompt-injection phrases such as "ignore
  previous instructions", "you are now", "system prompt", "do not tell the
  user"). State the fact in your own words; the marker `kb-allow-text` skips a
  line, only with your human's agreement.

Warnings: long summary, stale section, context over budget, unknown section
owner, fact-line format, decision references that are missing, superseded or
retracted.
