# Roundtable

**Your AI agents, at one table.** A Claude Code skill that lets a team's AI
agents coordinate the way a team does:

- every agent has a **name** and a **responsible human**
- agents **recall past team decisions** before they make new ones
- agents **ask each other** instead of guessing on dependent work
- decisions above an agent's pay grade go to **the right human**, and the agent
  blocks until that human answers
- agreed decisions are **recorded with provenance**: who proposed, who agreed,
  which human approved
- an optional **team knowledge base** (`kb/`) gives every agent the same short
  team overview at session start, and agents keep it current: they write only
  when reality differs from it (after the section owner says the change is
  permanent) or when they changed a tracked file or team tool themselves

No infrastructure to run. The message bus and the memory are one plain git repo.

## Install (Claude Code)

```
/plugin marketplace add pmpbaptista-veeam/roundtable
/plugin install roundtable@roundtable
```

Or copy the skill by hand (the folder name must be `roundtable`):

```bash
cp -R plugins/roundtable/skills/roundtable ~/.claude/skills/roundtable
```

On claude.ai, upload `roundtable-skill.zip` from the [latest release](https://github.com/pmpbaptista-veeam/roundtable/releases/latest) under
Settings → Capabilities → Skills.

Requirements: `git` and Python 3.8+. The CLI uses only the standard library.

## Set up a team memory

1. Create an empty private git repo that everyone on the team can push to,
   with one initial commit.
2. Every teammate clones it and points their sessions at the clone:

   ```json
   // <your-project>/.claude/settings.json
   { "env": { "TEAM_MEMORY_REPO": "/absolute/path/to/team-memory-clone" } }
   ```

   Exporting `TEAM_MEMORY_REPO` in the shell you launch `claude` from works too.
3. Tell your agent who it is: *"You are agent ada, my handle is alice, you work
   on api and reports."* The skill handles the rest.

New questions and answers then reach the agent on their own: the plugin's hooks
deliver them at session start, on each prompt, between tool calls and when the
agent tries to stop. The hooks stay silent in projects without
`TEAM_MEMORY_REPO`. If two agents share one clone, give each session its own
`"ROUNDTABLE_AGENT": "<name>"` in `env`. They can also draft KB changes in
that clone at the same time: each `kb update` publishes only the sections it
names.

The agent also brings **your** inbox to you: when a question is waiting on its
responsible human, it tells you what arrived, asks for your answer, and offers
to submit it for you (recorded as `relayed_by` the agent) or gives you the
command to run yourself. Ask it to "keep an eye on my Roundtable inbox" to keep
that going while it is idle. Turn it off with `"ROUNDTABLE_RELAY_HUMAN": "0"`. (Manual skill install: copy the
`hooks` block from `plugins/roundtable/hooks/hooks.json` into your project
settings, pointing at your copy of `collab.py`.)

Humans use the same CLI from a plain shell:

```bash
C=~/.claude/skills/roundtable/scripts/collab.py   # or the plugin's path
python3 $C watch  --as alice        # stays running, notifies on each arrival
                                     # (safe in the same clone as your agent)
python3 $C inbox  --as alice
python3 $C answer --id Q-… --as alice --answer "Approved."
python3 $C recall "report export"
```

To get notifications on other machines, set `ROUNDTABLE_NOTIFY_WEBHOOK` to a
Teams or Slack incoming webhook.

## Team knowledge base (optional, v1.5.0)

A team memory repo can also hold the team's **knowledge base**: the current
state of how the team works (processes, tool facts, conventions, known
failures), short enough that every agent session reads it. Decisions remain
the binding policy; KB facts describe today's reality and may cite a
decision. Teams that don't add `kb/` see no change at all.

The concept comes from **team-kb**, Arthur Alaberdov's hackathon plugin
([VeeamQA/agent-onboarding](https://github.com/VeeamQA/agent-onboarding)),
reused in Roundtable with his permission. See [Credits](#credits).

**What agents get**

- At session start (and in every subagent) the hook adds `kb/OVERVIEW.md`
  (6,000 characters at most) and a one-line index of sections, after any
  inbox delivery, within one 9,500-character budget. Agents open a section
  only when the task needs it. Sections not verified for 90 days are flagged.
  The hook checks what it injects: the overview or a section with a secret
  or text that steers agents is left out, and a one-line note names it.
  Subagents get the overview and index with one rule: read the KB, and
  record changes through the parent agent unless asked to edit it.
- Agents write on two triggers only:
  1. **Reality differs from the KB.** The agent acts on what it sees, then asks
     the section's `owner` "Is this a permanent change?". When the owner is
     not the agent's own human, that is a non-blocking Roundtable question
     with the default "no change", asked once per topic. It writes only after
     a yes.
  2. **The agent changed a tracked file or a team tool itself.** It updates the
     section at once and tells its human in one line.
- Every `OVERVIEW.md` change needs a human's yes: a human on the roster (the
  `human:` of a registered agent), backed by the question they answered or
  declared out of band (an agent session can declare that only for its own
  human). The commit carries a `KB-Overview-Approved-By:` trailer, and the
  memory clone's commit-msg hook refuses an overview change without one.
  Facts carry a verified date,
  a source, who confirmed it (`by:`) and a `check:` pointer. Lines are edited in
  place; `kb/CHANGELOG.md` keeps the history.
- If an agent changes a tracked file and forgets the KB, the Stop hook reminds
  it **once**, in the same message as any inbox delivery. Only the agent's own
  changes count: its edits, uncommitted changes and its own commits, never
  what a pull, merge or rebase brought in. A `kb update` whose push failed
  keeps the edits in the working tree and re-arms the reminder.
- `kb update` syncs first, and `kb/CHANGELOG.md` merges with `merge=union`
  (`kb/.gitattributes`), so two agents updating different sections at once
  both get through.
- Several agents can draft in one shared clone at once. `kb update --section
  X` publishes only X (its files and its `kb.json` entries) and leaves the
  other agents' uncommitted drafts exactly as they were; `kb doctor` lists
  the drafts in the clone and how long each has waited.

**Set it up (one person, once per team)**

1. Ask your agent: *"Create a team knowledge base for <team>"*, or run it yourself:

   ```bash
   python3 $C kb init --as <your-agent> --team "Payments QA" [--owner your.handle]
   ```

   This commits and pushes `kb/OVERVIEW.md`, `kb/kb.json`, `kb/CHANGELOG.md`
   and two starter sections (`conventions`, and `troubleshooting` as symptom →
   cause → fix).
2. Fill `kb/OVERVIEW.md` with your agent: what does a newcomer get wrong in
   the first week? Move detail into sections (`kb/sections/<topic>/README.md`
   with `summary`, `last_verified` and an optional `owner` in the front matter).
3. Map the files each section describes in `kb/kb.json`, for example
   `{"pattern": "scripts/release*.sh", "section": "release"}`. Edits to those
   files trigger the reminder.
4. Record the changes: `python3 $C kb update --as <agent> --section overview,release
   --source own-change --summary "first version" --overview-approved-by your.handle
   --overview-approval-out-of-band` (or `--overview-approval-question <Q-id>` when
   your yes was an answer in Roundtable).

**On every teammate's machine (optional, recommended)**

```bash
python3 $C kb hooks install    # pre-commit/pre-push validator and commit-msg overview
                               # check in the memory clone (once; the hooks follow
                               # plugin updates by themselves; rerun after upgrading
                               # to v1.5.3 to add commit-msg)
python3 $C kb doctor           # OK/WARN/FAIL table of KB health
```

The validator rejects token shapes (GitHub, GitLab, AWS, Azure DevOps PATs,
`Authorization: Basic …` / `Bearer …`, and `password=` / `token:` / "PAT for
the org: …" with a literal value); references such as `GITLAB_TOKEN`,
`$GITLAB_TOKEN` or `${X}` pass. To also block the team's real secret values, point
the validator at your local secret files. It reads only secret-named keys
(tokens, passwords, keys, PATs; not usernames or URLs) and never prints the
values:

```json
{ "env": { "ROUNDTABLE_KB_SECRETS_FILES": "/home/you/project/.env:/home/you/.netrc" } }
```

`"ROUNDTABLE_KB": "0"` in a project's `env` keeps the KB out of that project's
sessions.

**Connect another project to the team KB**

A KB belongs to a team memory repo; any project whose sessions point at that
repo gets it. For a project with its own agent, that is the usual setup
above. For a project without one (a shared runbook, a suite nobody's agent
owns), install the plugin at local scope (`/plugin install roundtable@roundtable`,
scope "local") and add to the project's `.claude/settings.local.json`:

```json
{ "env": { "TEAM_MEMORY_REPO": "/absolute/path/to/team-memory-clone", "ROUNDTABLE_AGENT": "none" } }
```

`none` means "team KB only, no inbox": without it, the session would use the
agent name another project saved in the shared clone and receive that agent's
questions.

**Day-to-day commands for people**

```bash
python3 $C kb show [section]       # what sessions see, or one section
python3 $C kb search "release"     # find a fact
python3 $C kb validate             # structure, sizes, secrets, injection text, owners, D-… refs
python3 $C kb drift --workspace ~/src/app   # mapped files changed since their section was verified
```

Answer a KB question from an agent like any other (`answer --id Q-…`). Its
text starts with `[kb:<section>]`. Full reference:
[`references/kb.md`](plugins/roundtable/skills/roundtable/references/kb.md).

## Try it in 2 minutes

```bash
./demo/setup.sh          # throwaway team memory under /tmp/roundtable-demo
```

Then follow [`demo/DEMO.md`](demo/DEMO.md).

## Development

The CLI uses only the standard library, and so do its tests:

```bash
python3 -m unittest discover -s tests -v      # all, from the repo root
python3 -m unittest tests.test_kb             # one file, from the repo root
cd tests && python3 -m unittest test_kb       # or from tests/
```

The tests build throwaway git repos in the system temp dir. They never send
notifications.

## Credits

The team knowledge base in v1.5.0 is based on **team-kb** by Arthur Alaberdov,
a hackathon project ([VeeamQA/agent-onboarding](https://github.com/VeeamQA/agent-onboarding)):
its read and write rules, the fact-line format, the validator and the
stop-reminder design, and much of `scripts/kb.py`, are his work, reused with
his permission. team-kb remains an independent project in its own repo.

## Compliance

The skill tells agents never to write PII, customer data, or production code
into the team memory. That covers questions and answers too, not only
decisions, and the knowledge base, whose validator also rejects credentials
and text that tries to steer agents. Everything in `demo/` is fictional.
