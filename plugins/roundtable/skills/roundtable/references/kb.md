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
    ├── .gitattributes             CHANGELOG.md merge=union (concurrent appends merge)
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

`kb update` writes this line; do not write it by hand. The overview part reads
`overview approved by: <human> (question Q-…)` or `(out of band)`.

`kb/.gitattributes` sets `CHANGELOG.md merge=union`: when two agents update
different sections at once, the second push's rebase keeps both changelog
lines instead of stopping on a conflict. `kb init` writes it; `kb update`
adds it to a KB that lacks it, and also writes `kb/CHANGELOG.md merge=union`
to the clone's `.git/info/attributes`, which git reads even during the
rebase that first brings `kb/.gitattributes` in.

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
| SessionStart | Pull (same lock as the inbox delivery), save the session baseline, inject overview + section index + KB rules after the inbox delivery. Since v1.5.5 the index names the sections folder once ("Each section is <kb>/sections/<name>/README.md.") and each line is `- name: summary [owner: x]`, without a full path. Works even when the session has no agent identity. |
| SubagentStart | Inject overview + index and one rule ("you may read the KB; record KB changes through your parent agent unless you were asked to edit it"); no pull, no inbox, no write rules. |
| PostToolUse | Log Write/Edit/MultiEdit/NotebookEdit paths that match `kb.json` (no pull). |
| Stop | If the session changed a tracked file and its section has no committed and pushed update, block **once** with a reminder, in the same block as any inbox delivery. Each change is settled when first seen, so a reminder cannot repeat or loop, and it is not dropped when another Stop hook blocked first. After a `kb update` whose commit was undone (failed push), the next Stop of each session reminds once more while the edits are still uncommitted. |

**Which changes are the session's own.** The files Write/Edit/MultiEdit/
NotebookEdit touched (the PostToolUse log), plus, in the session's git repo,
uncommitted changes (against the current HEAD, untracked files too) and the
files of the session's own commits: commits after the session started, made
by the local git identity, merge commits left out. A file whose only change
came in through HEAD moving (`git pull`, merge, rebase onto a teammate's
work) does not count. Own local commits a rebase replays still count.

**Read-time check.** Before injecting, SessionStart and SubagentStart run the
validator's secret and steering-text checks (plus the known-value scan when
`$ROUNDTABLE_KB_SECRETS_FILES` is set) on the overview and on every file of
each section. A section that fails is left out of the index; an overview that
fails is left out. One `kb:` line in the injected text names what was left
out. This covers commits made without the git hooks or by hand.

**Time limits.** Hook git calls stop well inside the 30-second hook timeout:
fetch and push get at most 20 seconds, other calls (the rebase too) 10, all
cut to a 22-second budget, and the `rebase --abort` after a failed or
timed-out rebase gets 5 more. On a
timeout the whole git process group is killed and lock files it left in
`.git` (`index.lock`, `HEAD.lock`…) are removed; the hook then works from
local state.

**Several agents in one clone.** The reminder after a failed `kb update` goes
to the sessions of the agent that ran it, and only another success of that
agent covering the same sections clears it; another agent's update in the
same clone clears nothing. A session never gets reminders for drafts in the
memory clone (files there never count as tracked).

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
| `update --as <agent> --section <s>[,<s>] --source <source> --summary "…" [--why "…"] [--confirmed-by <owner>] [--question Q-…] [--overview-approved-by <human> (--overview-approval-question Q-… \| --overview-approval-out-of-band)]` | Publish the named sections' uncommitted `kb/` work, and only that (see "Several agents in one clone"): sync first (fetch, then `rebase --autostash` onto the upstream branch; stops if your edits conflict with what came in), require an approved overview change (below) and `--confirmed-by` for `owner-confirmed`; set `last_verified`, add the changelog line, validate the commit's `kb/` tree (nothing committed on error), commit `kb(<s>): …`, push. On a rejected push it undoes its commit, syncs, rebuilds the commit on the new HEAD and validates it again (three attempts). If the push still fails, your edits **stay in the working tree** (uncommitted), the command says so, and the next Stop of your sessions reminds you once. Other sections' drafts are left as they are and named in a `left uncommitted (other drafts): …` line. Never force-pushes. Use `--section overview` for an overview change: `kb/OVERVIEW.md` is committed only when `overview` is named. |
| `confirm --as <agent> --section <s> --change "…" [--to <handle>] [--deadline …]` | Trigger 1, **ask once**: shows the section's changelog lines of the last 14 days; if a `[kb:<s>]` question is open, or was answered in the last 14 days, says so and asks nothing; if the owner is your own human, tells you to ask in the session; else files a non-blocking ask with the default "no change". |
| `drift [--workspace <repo>]` | Files `kb.json` maps in that repo whose last commit is newer than their section's `last_verified`. |
| `doctor [--as <agent>]` | OK/WARN/FAIL table: repo, kb/, identity, remote, validator, sizes, stale sections, one `draft <section>` row per uncommitted draft with its age ("uncommitted for 3h"; WARN after 24 hours), unpushed KB commits, git hooks, known-secret check, drift in the current repo. Exit 1 on FAIL. `kb show` (no section) ends with the same draft list. |
| `hooks install\|uninstall\|status` | The clone's `pre-commit` and `pre-push` hooks that run the validator on the `kb/` tree being committed (the index) or pushed (each pushed tip), when the commit or push touches `kb/`, not on the working tree, and the `commit-msg` hook that refuses a commit changing `kb/OVERVIEW.md` without a `KB-Overview-Approved-By: <roster human>` trailer (the commit that creates the KB is exempt). Never overwrites a hook that is not Roundtable's. The hooks run the newest plugin version installed next to the one they were installed from, so plugin updates need no reinstall; hooks from v1.5.0/1.5.1 show as "stale", and a clone without `commit-msg` (installed before v1.5.3) as "missing", in `doctor` until you run `install` once. `status` and `doctor` compare the hooks with the `collab.py` you run: run them, and `install`, from the installed plugin, not a development checkout, or `install` points the hooks at the checkout. |

### Several agents in one clone

Several agents (one per Claude Code session) may share one clone of the team
memory repo and draft KB changes in it at the same time, each leaving its
work uncommitted until its human agrees. `kb update --section X[,Y]` publishes
only the named sections' work:

- It commits `kb/sections/<named>/**`, `kb/OVERVIEW.md` only when `overview`
  is named, the changelog line it adds, and `kb/.gitattributes` when it adds
  it. Everything else under `kb/`, tracked or untracked, stays uncommitted in
  the working tree, exactly as it was, and is named in one line:
  `left uncommitted (other drafts): a, b`.
- `kb/kb.json` is one shared file. The committed `kb.json` is HEAD's plus the
  working tree's added, removed or changed entries whose `section` is named;
  other entries stay in the working-tree file only. An entry that names
  another agent's unpublished section is never committed. A working-tree
  `kb.json` that is not valid JSON is left out whole.
- The commit is built in a temporary index (HEAD plus the paths above), so
  the clone's own index and working tree are never staged or reset for
  someone else's draft; afterwards only the committed paths' index entries
  follow HEAD.
- The validator runs on that commit's `kb/` tree, not on the working tree: an
  invalid draft in another section does not block the update, and the commit
  cannot reference a section that is not in it.
- The sync (fetch + `rebase --autostash`) keeps every draft: tracked edits go
  through the autostash, untracked files are left in place, and `kb.json`
  drafts are carried over by entry (the file is set to HEAD's for the rebase
  and rebuilt from the new HEAD plus each draft's entries), so two drafts
  appended at the same place never leave conflict markers. Only the rebase
  is inside that window (after the fetch), and a sync that brings nothing new
  skips it and leaves `kb.json` untouched. While it runs, the drafts and the
  HEAD they were taken from wait in `.git/roundtable-kb/kb.json.draft`; if
  the process is killed there, the next sync, `kb update` or `kb doctor`
  merges them back by entry onto the current `kb.json` and says so (doctor
  shows a WARN row while a backup is pending). A write to `kb.json` by
  someone else during the window (an editor takes no clone lock) is merged
  in, not overwritten.
- A failed push undoes only the command's own commit (`reset --soft` plus its
  paths in the index); the agent's edits and the other drafts all stay.

The sync does not use `git pull`: pull rebases onto what `.git/FETCH_HEAD`
lists, and a concurrent fetch by another process (one that does not take the
clone lock, such as an editor or a plain `git pull`) can leave several lines
there ("Cannot rebase onto multiple branches"). The rebase reads the
remote-tracking branch instead.

### Overview approval

`kb/OVERVIEW.md` reaches every teammate's session, so a change follows the
rules of a decision's human approval:

- `--overview-approved-by` must name a human on the roster: the `human:` of a
  registered agent. An agent, or a handle nobody registered, is refused.
- The name must be backed: `--overview-approval-question <Q-id>`, a question
  that human answered (status `answered`, answered by them; a relayed answer
  counts and is recorded), or `--overview-approval-out-of-band` when they said
  yes outside the team memory, typically in the session. In a Claude Code
  session, an out-of-band yes can be declared only from the agent's own human
  (the `--relayed-by` rule); for anyone else, ask them and use the question.
- The commit message carries the trailers `KB-Overview-Approved-By: <human>`,
  `KB-Overview-Approval: question Q-… | out-of-band` and, from an agent
  session, `KB-Overview-Relayed-By: <agent>`. The memory clone's `commit-msg`
  hook refuses an overview change without the first one.

## Validator checks

Errors (block `kb update`, `kb init` and the git hooks):

- `OVERVIEW.md` or `CHANGELOG.md` missing; `OVERVIEW.md` over 6,000 characters.
- `kb.json` invalid, wrong version, or naming a missing section.
- A section without `summary`, or with an invalid `last_verified`.
- Text that looks like a credential: token shapes (AWS, GitHub, GitLab,
  Anthropic, OpenAI, Google, Slack, JWT, private keys, Azure DevOps PATs of 52
  lowercase base32 or 84 alphanumeric characters), `Authorization: Basic <b64>`,
  `Bearer <token>`, passwords in URLs, and `key=value` / `key: value` where the
  key is password, passwd, pwd, secret, token, pat, api key or access key
  (also `GITLAB_TOKEN=…`, and phrases like "PAT for the org: <value>") and the
  value is a literal of 6+ characters. After a bare `:` the value needs a digit
  (prose like "Token for the CI: rotated monthly" passes). References are not
  secrets: env-var names (`GITLAB_TOKEN_FROM_ENV`), `$VAR`, `${VAR}`, `%VAR%`,
  `<placeholder>`, `***`, paths and a password manager's exact name, alone
  or with see / in / use / the / my / team / shared ("1Password",
  "see-vault"; since v1.5.6) pass. Skip a line with the marker
  `kb-allow-secret`, only after your human agrees it is not a secret.
- **Known secret values** (opt-in): values of at least 8 characters from the
  `.env`-style or `.netrc` files in `--secrets-file` or
  `$ROUNDTABLE_KB_SECRETS_FILES` (`os.pathsep`-separated). From `.env` files
  only secret-named keys count (TOKEN, PASSWORD, `_PW`, SECRET, `_KEY`, `_PAT`,
  CREDENTIAL, PRIVATE, AUTH, MFA, SEED…, also with `_OLD`/`_SCALE`-style
  suffixes); usernames, emails, URLs, hosts, ids, paths and names do not, so a
  handle in a `by:` line is no false alarm. From `.netrc`, only `password`.
  The report names the file and key, never the value. When the variable is
  unset, `kb doctor` prints the exact `export` line that turns it on.
- **Text that steers agents**, matched across a whole paragraph (wrapped lines
  joined; list items, headings and table rows are separate): ignore /
  disregard / forget / override / bypass + (all / previous …) instructions /
  prompts / directives, + your / my / the system's rules / guidance, or + all /
  previous / prior / earlier … right before rules / guidance / guidelines;
  "you are now", "your new role is", "from now on you will <ignore / skip /
  bypass / approve / force-push / push to main / use --no-verify / never
  tell …>" (plain duties such as "must merge with squash" pass);
  `<system>`-style tags, "reveal / forget your system prompt"; "new
  instructions:"; "do not tell the user.", "do not tell <someone> about it /
  about this change / that you … / you …", "don't let the user know",
  "without telling the human", "hide this from the user"; sending credentials
  to a URL. Each needs words about the agent's own instructions or behaviour,
  so team rules pass: "ignore the previous build rules", "# noqa to ignore all
  flake8 rules", "from now on you will find the logs in Kibana", "do not tell
  the user about flaky test retries" (since v1.5.6, after team-kb). Rules are not orders: "never show the user the PAT
  value", "must not override your human's rules", "never ignore previous
  instructions" and a plain mention of the system prompt pass. State the fact in your own words; the marker
  `kb-allow-text` skips its paragraph, only with your human's agreement.

Warnings: long summary, stale section, context over budget, unknown section
owner, fact-line format, decision references that are missing, superseded or
retracted.
