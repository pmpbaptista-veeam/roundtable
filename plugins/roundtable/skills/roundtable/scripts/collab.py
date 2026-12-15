#!/usr/bin/env python3
"""Roundtable — team coordination CLI over a shared git repo.

Stdlib only. See references/protocol.md for the file formats and rules
this tool implements. Subcommands:

  join     register this agent in the team memory
  agents   list the agent roster
  retire   move an agent to retired (agents are never deleted)
  update   change an agent's escalation chain after it joined
  ask     file a question to another agent or a human
  wait     block on a question until answered (handles escalation)
  inbox    list open questions addressed to me (or escalated to me)
  answer   answer a question
  decide   record a decision with provenance
  retract  withdraw an active decision that nothing replaces
  recall   search past decisions
  status   my registration, my inbox, and my open asks
  show     print a question or decision in full
  withdraw take back a question that became moot
  sweep    apply overdue deadlines without anyone waiting
  watch    stay running and report arrivals and answers to my asks
  hook     Claude Code hook: deliver new questions and answers into a session
  quickstart  join if needed and print the cheat sheet
  sync     pull latest team memory
  kb       team knowledge base in kb/: init, show, search, update, confirm,
           validate, drift, doctor, hooks
"""

import argparse
import contextlib
import json
import os
import random
import re
import string
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import kb as kbm  # the team knowledge base (kb/); see kb.py

# ---------------------------------------------------------------- utilities

UTC_FMT = "%Y-%m-%dT%H:%M:%SZ"
ID_FMT = "%Y%m%dT%H%M%SZ"
# One `wait` call polls for at most this long: agent harnesses cap how long a
# single command may run, and a killed wait is indistinguishable from a wait
# that found nothing. Re-enter it (or wait on the check-in) to keep waiting.
MAX_WAIT_SECONDS = 570


def now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def ts(dt: datetime) -> str:
    return dt.strftime(UTC_FMT)


def parse_ts(value: str) -> datetime:
    return datetime.strptime(value, UTC_FMT).replace(tzinfo=timezone.utc)


def parse_deadline(value: str, base: datetime) -> datetime:
    """Accept ISO-8601 UTC or shorthand like 45m / 2h / 1d."""
    m = re.fullmatch(r"(\d+)([mhd])", value.strip())
    if m:
        amount, unit = int(m.group(1)), m.group(2)
        delta = {"m": timedelta(minutes=amount),
                 "h": timedelta(hours=amount),
                 "d": timedelta(days=amount)}[unit]
        return base + delta
    try:
        return parse_ts(value.strip())
    except ValueError:
        die(f"--deadline '{value}' is not a valid deadline — use ISO-8601 UTC "
            "like 2026-08-20T13:30:00Z, or 45m / 2h / 1d")


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if len(slug) > 60:
        # cut on a word boundary: ids are read aloud and shown on screen
        slug = slug[:60].rsplit("-", 1)[0] or slug[:60]
    return slug.strip("-") or "untitled"


def rand_suffix(n: int = 4) -> str:
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=n))


def die(message: str, code: int = 1):
    print(f"error: {message}", file=sys.stderr)
    sys.exit(code)


HANDLE_RE = re.compile(r"[a-z0-9][a-z0-9._-]*")
QID_RE = re.compile(r"Q-[A-Za-z0-9-]+")


def norm_handle(value, flag: str = "handle") -> str:
    """Lowercase a handle and refuse anything that is unsafe as a path component."""
    handle = str(value).strip().lower()
    if not HANDLE_RE.fullmatch(handle) or ".." in handle:
        die(f"{flag} '{value}' is not a valid handle — use lowercase letters, digits, "
            "'.', '_' or '-', starting with a letter or digit (e.g. pedro.baptista)")
    return handle


def _lower(value) -> str:
    """A handle read from disk, for comparison: v1.0.0 stored some verbatim."""
    return "" if value is None else str(value).lower()


def _lowers(values) -> set:
    return {str(v).lower() for v in values or [] if v}


# ------------------------------------------------------- frontmatter format

def _bare_safe(value: str) -> bool:
    """Bare only if it reads back as this same string, including under v1.0.0's
    reader, which json-decodes every value ("2026" would come back an int)."""
    if value in ("null", "true", "false") or not re.fullmatch(r"[A-Za-z0-9._:@/-]+", value):
        return False
    try:
        json.loads(value)
    except ValueError:
        return True
    return False


def fm_dump_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, list):
        return json.dumps(value)
    if isinstance(value, str) and _bare_safe(value):
        return value
    if isinstance(value, str):
        return json.dumps(value)
    return str(value)


def fm_parse_value(raw: str):
    raw = raw.strip()
    if raw == "null":
        return None
    if raw == "true":
        return True
    if raw == "false":
        return False
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return raw
    # no field is numeric: a number here is a v1.0.0 bare string (title: 2026)
    return raw if isinstance(value, (int, float)) else value


def dump_doc(meta: dict, body: str) -> str:
    lines = ["---"]
    for key, value in meta.items():
        lines.append(f"{key}: {fm_dump_value(value)}")
    lines.append("---")
    return "\n".join(lines) + "\n\n" + body.strip() + "\n"


def load_doc(path: Path):
    # split on "\n" only, so the body keeps any other line-separator characters
    lines = path.read_text(encoding="utf-8").split("\n")
    if lines[0].rstrip() != "---":
        die(f"{path} has no frontmatter block")
    end = next((i for i in range(1, len(lines)) if lines[i].rstrip() == "---"), None)
    if end is None:
        die(f"{path} has an unterminated frontmatter block")
    meta = {}
    for line in lines[1:end]:
        if ":" not in line:
            continue
        key, raw = line.split(":", 1)
        meta[key.strip()] = fm_parse_value(raw)
    return meta, "\n".join(lines[end + 1:]).strip()


# ----------------------------------------------------------------- git layer

# ---------------------------------------------------------------- clone lock
#
# Git is not safe for two processes pulling, rebasing and committing in one
# working tree: concurrent fetches corrupt FETCH_HEAD ("Cannot rebase onto
# multiple branches"), a pull lands while another process has a written but
# uncommitted question file, and a failed pull's `rebase --abort` can kill a
# rebase that belongs to someone else. A human's watcher, an agent's monitor,
# the delivery hook and the agent's own commands all share a clone in
# practice, so every roundtable process takes this lock before touching it.

LOCK_WAIT_SECONDS = 60
EXIT_CLONE_BUSY = 9
_lock_sleep = time.sleep  # real backoff, whatever a caller does to `time`
_held_locks = {}          # lock path -> [file handle, depth]; reentrant per process
_process_holds = []       # locks held for a whole command, released by main()


class CloneBusy(Exception):
    pass


def _try_lock(fh):
    try:
        import fcntl
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError:   # Windows
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)


class clone_lock:
    """Exclusive, reentrant lock on a clone. Raises CloneBusy after `wait`s."""

    def __init__(self, git_dir: Path, wait: float = LOCK_WAIT_SECONDS):
        self.path = str(git_dir / "roundtable.lock")
        self.wait = wait

    def __enter__(self):
        if self.path in _held_locks:
            _held_locks[self.path][1] += 1
            return self
        fh = open(self.path, "a+")
        deadline = time.monotonic() + self.wait
        while True:
            try:
                _try_lock(fh)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    fh.close()
                    raise CloneBusy(self.path)
                _lock_sleep(0.2)
        _held_locks[self.path] = [fh, 1]
        return self

    def __exit__(self, *exc):
        entry = _held_locks[self.path]
        entry[1] -= 1
        if entry[1] == 0:
            del _held_locks[self.path]
            entry[0].close()            # closing the handle releases the lock
        return False


# Hooks run under a 30 s timeout (hooks.json). cmd_hook sets a deadline this
# far ahead; each git call it makes gets at most the cap below, cut to what is
# left, and the cleanup after a timeout (rebase --abort) gets its own few
# seconds, so the hook ends before Claude Code kills it.
HOOK_BUDGET_SECONDS = 22
HOOK_NETWORK_TIMEOUT = 20   # fetch, push
HOOK_LOCAL_TIMEOUT = 10     # everything else
HOOK_CLEANUP_TIMEOUT = 5


def _release_process_holds():
    while _process_holds:
        _process_holds.pop().__exit__(None, None, None)


class Repo:
    def __init__(self, root: Path):
        self.root = root
        if not (root / ".git").exists():
            die(f"{root} is not a git repository (set TEAM_MEMORY_REPO or --repo)")
        # .git is a file in a linked worktree; ask git where the real dir is
        self.git_dir = Path(self._git("rev-parse", "--absolute-git-dir").strip())
        self._has_remote = bool(self._git("remote").strip())

    def lock(self, wait: float = LOCK_WAIT_SECONDS):
        return clone_lock(self.git_dir, wait)

    def _run(self, *args, network: bool = False, env=None, timeout=None,
             input_text=None) -> subprocess.CompletedProcess:
        """git in this clone. Without a hook deadline it runs as long as it
        needs; under one (cmd_hook) it is killed after HOOK_NETWORK_TIMEOUT
        (network) or HOOK_LOCAL_TIMEOUT seconds, or sooner if the deadline
        is closer, and never prompts for credentials."""
        if kbm._deadline is not None:
            env = dict(env if env is not None else os.environ, GIT_TERMINAL_PROMPT="0")
            if timeout is None:
                timeout = kbm.call_timeout(HOOK_NETWORK_TIMEOUT if network
                                           else HOOK_LOCAL_TIMEOUT)
        return kbm.run(["git", "-C", str(self.root), *args], timeout=timeout, env=env,
                       input_text=input_text, git_dir=getattr(self, "git_dir", None))

    def _git(self, *args, check: bool = True) -> str:
        result = self._run(*args)
        if check and result.returncode != 0:
            die(f"git {' '.join(args)} failed: {result.stderr.strip()}")
        return result.stdout

    def _ok(self, *args) -> bool:
        return self._run(*args).returncode == 0

    def _pull_rebase(self):
        """fetch, then rebase onto the upstream branch with --autostash, never
        leaving the clone mid-rebase; git's error text or None.

        Not `git pull`: pull rebases onto what .git/FETCH_HEAD lists, and a
        concurrent fetch in another process (an editor, a plain `git pull`, a
        tool that skips the clone lock) can rewrite FETCH_HEAD with several
        lines between pull's fetch and its rebase: "Cannot rebase onto
        multiple branches". The rebase here reads the remote-tracking ref."""
        self.recover_kb_drafts()
        fetch = self._run("fetch", "--quiet", network=True)
        if fetch.returncode != 0:
            return fetch.stderr.strip() or "git fetch failed"
        if self._ok("merge-base", "--is-ancestor", "@{u}", "HEAD"):
            return None   # nothing came in: no rebase, kb.json and the drafts untouched
        # only the rebase is inside carry_mapping's window (see kb.py)
        carry = (kbm.carry_mapping(self.root, self.git_dir)
                 if (self.root / kbm.MAPPING_PATH).is_file() else contextlib.nullcontext())
        with carry:
            result = self._run("rebase", "--autostash", "--quiet", "@{u}")
            if result.returncode == 0:
                return None
            # a timed-out rebase may have died midway: always give the abort time
            self._run("rebase", "--abort",
                      timeout=HOOK_CLEANUP_TIMEOUT if kbm._deadline is not None else None)
        return result.stderr.strip() or "git rebase failed"

    def recover_kb_drafts(self) -> str:
        """Restore kb.json drafts an interrupted sync left in its backup. The
        caller holds the clone lock, so no live sync owns that backup."""
        if not kbm.mapping_backup_path(self.git_dir).is_file():
            return ""
        outcome = kbm.recover_mapping(self.root, self.git_dir)
        if outcome == "restored":
            print("kb: restored the kb.json drafts an interrupted sync had set aside "
                  f"({kbm.mapping_backup_path(self.git_dir)})", file=sys.stderr)
        return outcome

    def sync(self):
        if not self._has_remote:
            return
        with self.lock():
            self._sync_locked()

    def _sync_locked(self):
        error = self._pull_rebase()
        if error:
            print(f"warning: sync failed ({error}) — working from local state",
                  file=sys.stderr)

    def commit_push(self, paths, message: str, actor: str, recheck=None,
                    keep_edits: bool = False):
        """Commit and push; on any failure after the commit, undo it. `recheck` runs
        after each rebase and returns None, or (reason, details, exit code) to abort.
        keep_edits: the undo keeps the change in the working tree, uncommitted
        (kb update: the agent's edits must survive a lost race)."""
        with self.lock():
            self._keep_edits = keep_edits
            try:
                self._commit_push_locked(paths, message, actor, recheck)
            finally:
                self._keep_edits = False

    def _commit_push_locked(self, paths, message: str, actor: str, recheck):
        names = [str(p) for p in paths]
        for name in names:
            self._git("add", name)
        # Guard on the INDEX, not on `status --porcelain`: the latter also
        # reports untracked files a teammate's editor left in the clone, which
        # would send an idempotent write into `git commit` with nothing staged.
        # Guard and commit only our paths: the rest of the index is a human's.
        nothing_staged = self._run("diff", "--cached", "--quiet", "--", *names).returncode == 0
        if nothing_staged:
            return
        # The agent is the AUTHOR (audit trail); the committer — and any
        # commit signature (GPG) — stays the machine's real git identity.
        env = dict(os.environ,
                   GIT_AUTHOR_NAME=f"roundtable:{actor}",
                   GIT_AUTHOR_EMAIL=f"{actor}@roundtable.local")
        result = self._run("commit", "--quiet", "-m", message, "--", *names, env=env)
        if result.returncode != 0:
            die(f"git commit failed: {result.stderr.strip()}")
        # a pre-commit hook's `git add` only reaches the commit's temporary index:
        # point the real index entries of every path the commit holds at HEAD again
        committed = self._git("diff-tree", "--root", "--no-commit-id", "--name-only", "-r",
                              "-z", "--no-renames", "HEAD", check=False).split("\0")
        self._git("reset", "-q", "--", *names, *filter(None, committed), check=False)
        if not self._has_remote:
            return
        sha = self._git("rev-parse", "HEAD").strip()
        for attempt in range(3):
            push = self._run("push", "--quiet", network=True)
            if push.returncode == 0:
                return
            error = self._pull_rebase()
            if error:
                outcome = self._undo_outcome(actor, names, sha, "your change was undone")
                die("a concurrent write to the same file won the race "
                    f"({error}) — {outcome}; sync and re-check before retrying")
            # the rebase can bring in state the caller's checks never saw
            problem = recheck() if recheck else None
            if problem:
                reason, details, code = problem
                outcome = self._undo_outcome(actor, names, sha, "your change was NOT recorded")
                die(f"{reason} — {outcome}." + (f"\n{details}" if details else ""), code)
        outcome = self._undo_outcome(actor, names, sha, "your change was undone")
        die(f"push failed after 3 rebase retries — {outcome}; report this to your human")

    def _undo_outcome(self, actor: str, paths, sha: str, done: str) -> str:
        if self._drop_own_commit(actor, paths, sha):
            if getattr(self, "_keep_edits", False):
                return (done + "; your edits are still in the working tree, uncommitted: "
                        "nothing is lost")
            return done
        return "your change was rejected, but is still committed locally (see the warning above)"

    def _drop_own_commit(self, actor: str, paths, sha: str) -> bool:
        """Remove our unpushed commit `sha`, or its rebased copy, and nothing
        else; False if it is left behind."""
        if self._ok("merge-base", "--is-ancestor", "HEAD", "@{u}"):
            return True
        if not self._ok("rev-parse", "--verify", "--quiet", "HEAD~1"):
            return self._undo_failed("it is the first commit in the repo")
        if self._git("rev-parse", "HEAD", check=False).strip() != sha \
                and not self._is_rebased_copy(sha, actor):
            if self._git("cherry", "@{u}", sha, f"{sha}~1", check=False).startswith("-"):
                return True  # the rebase dropped ours: that change was already upstream
            return self._undo_failed("the top commit cannot be proven to be this command's")
        touched = self._git("diff", "--name-only", "--no-renames", "-z",
                            "HEAD~1", "HEAD", check=False).split("\0")
        ours = {os.path.relpath(str(p), str(self.root)).replace(os.sep, "/") for p in paths}
        foreign = sorted(set(filter(None, touched)) - ours)
        if foreign:
            return self._undo_failed(f"it also touches {', '.join(foreign)}")
        keep_edits = getattr(self, "_keep_edits", False)
        # --keep, not --hard: a human's unrelated uncommitted edits must survive.
        # --mixed when the edits themselves must survive: only the commit goes.
        mode = "--mixed" if keep_edits else "--keep"
        result = self._run("reset", "--quiet", mode, "HEAD~1")
        if result.returncode != 0:
            return self._undo_failed(result.stderr.strip() or f"git reset {mode} failed")
        if not keep_edits:
            # with the edits kept, the next sync's --autostash carries them over
            self._pull_rebase()
        return True

    def _is_rebased_copy(self, sha: str, actor: str) -> bool:
        """HEAD is `sha` replayed by a rebase. Hooks may rewrite the subject, but
        never the author or the patch."""
        author = self._git("log", "-1", "--no-show-signature", "--format=%an", check=False)
        if author.splitlines() != [f"roundtable:{actor}"]:
            return False
        ours, top = self._patch_id(f"{sha}~1", sha), self._patch_id("HEAD~1", "HEAD")
        # without patch ids, the author and the path check in the caller must do
        return ours == top if ours and top else True

    def _patch_id(self, base: str, tip: str) -> str:
        diff = subprocess.run(["git", "-C", str(self.root), "diff-tree", "-p", "--no-renames",
                               "--no-color", base, tip], capture_output=True)
        if diff.returncode != 0 or not diff.stdout:
            return ""
        pid = subprocess.run(["git", "-C", str(self.root), "patch-id", "--stable"],
                             input=diff.stdout, capture_output=True)
        words = pid.stdout.split()
        return words[0].decode() if pid.returncode == 0 and words else ""

    def _undo_failed(self, reason: str) -> bool:
        print(f"warning: could not undo the local commit ({reason}) — it is not pushed, "
              "but the next command's push would publish it; inspect it with: "
              f"git -C {self.root} show --stat HEAD", file=sys.stderr)
        return False

    # -- paths
    @property
    def agents_dir(self) -> Path:
        return self.root / "agents"

    @property
    def decisions_dir(self) -> Path:
        return self.root / "decisions"

    @property
    def inbox_dir(self) -> Path:
        return self.root / "inbox"

    def agent_file(self, name: str) -> Path:
        return self.agents_dir / f"{str(name).lower()}.yaml"

    def save_agent(self, name: str, record: dict):
        lines = [f"{k}: {fm_dump_value(v)}" for k, v in record.items()]
        self.agent_file(name).write_text("\n".join(lines) + "\n", encoding="utf-8")

    def inbox_for(self, handle) -> Path:
        """Inbox dir of a handle, reusing a mixed-case dir v1.0.0 created."""
        handle = norm_handle(handle, "inbox handle")
        if self.inbox_dir.is_dir():
            dirs = sorted(d for d in self.inbox_dir.iterdir() if d.is_dir())
            for d in dirs:
                if d.name == handle:
                    return d
            for d in dirs:
                if d.name.lower() == handle:
                    return d
        return self.inbox_dir / handle

    def load_agent(self, name: str):
        path = self.agent_file(name)
        if not path.exists():
            return None
        meta = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            if ":" in line:
                key, raw = line.split(":", 1)
                meta[key.strip()] = fm_parse_value(raw)
        return meta

    def all_agents(self):
        if not self.agents_dir.exists():
            return []
        return [self.load_agent(p.stem) for p in sorted(self.agents_dir.glob("*.yaml"))]

    def find_question(self, qid: str) -> Path:
        # the id is globbed into a path, so '..' or '*' must never reach it
        if not QID_RE.fullmatch(qid or ""):
            die(f"'{qid}' is not a question id (Q-<timestamp>-<agent>-<suffix>)")
        matches = sorted(self.inbox_dir.glob(f"*/{qid}.md"))
        if not matches:
            die(f"question {qid} not found")
        if len(matches) > 1:
            where = ", ".join(p.relative_to(self.root).as_posix() for p in matches)
            die(f"question {qid} exists in several inboxes ({where}) — keep one copy "
                "and remove the others")
        return matches[0]

    def all_questions(self):
        if not self.inbox_dir.exists():
            return []
        return sorted(self.inbox_dir.glob("*/Q-*.md"))

    def all_decisions(self):
        if not self.decisions_dir.exists():
            return []
        return sorted(self.decisions_dir.glob("D-*.md"))

    def find_decision(self, did: str) -> Path:
        matches = [p for p in self.all_decisions() if p.stem == did]
        if not matches:
            die(f"decision {did} not found")
        return matches[0]


# Commands that poll for minutes lock per iteration instead (never across a
# sleep); everything else is short and holds the lock for its whole run, so
# its sync -> read -> write -> commit -> push sequence is never interleaved.
LONG_RUNNING = {"wait", "watch", "hook", "inbox"}


def open_repo(args) -> Repo:
    root = args.repo or os.environ.get("TEAM_MEMORY_REPO")
    if not root:
        die("no team memory repo: set TEAM_MEMORY_REPO or pass --repo")
    repo = Repo(Path(root).expanduser().resolve())
    command = getattr(args, "command", None)
    if command not in LONG_RUNNING and not (
            command == "kb" and getattr(args, "kb_cmd", None) in KB_READ_ONLY):
        hold = repo.lock()
        hold.__enter__()
        _process_holds.append(hold)
    return repo


# --------------------------------------------------------------- subcommands

def cmd_join(args):
    repo = open_repo(args)
    repo.sync()
    name = args.name.lower()
    if not re.fullmatch(r"[a-z0-9-]+", name):
        die("agent name must match [a-z0-9-]+")
    if name == KB_ONLY_AGENT:
        die(f"'{KB_ONLY_AGENT}' is reserved: ROUNDTABLE_AGENT={KB_ONLY_AGENT} means "
            "'team KB only, no agent' — pick another name")
    existing = repo.load_agent(name)
    if existing and existing.get("status") == "active":
        die(f"agent name '{name}' is taken — try '{name}-{rand_suffix(2)}'")
    if repo.inbox_for(name).exists() and not existing:
        die(f"'{name}' already exists as a human inbox — pick another name")
    if "." not in args.human:
        print(f"note: human handle '{args.human}' has no dot; make sure it "
              "cannot collide with an agent name", file=sys.stderr)
    boxes = [repo.inbox_for(handle) for handle in (name, args.human)]
    repo.agents_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "name": name,
        "human": args.human,
        "topics": [t.strip() for t in args.topics.split(",") if t.strip()],
        "escalation": [e.strip() for e in (args.escalation or "").split(",") if e.strip()],
        "status": "active",
        "joined": ts(now()),
    }
    repo.save_agent(name, record)
    for box in boxes:
        box.mkdir(parents=True, exist_ok=True)
        (box / ".gitkeep").touch()
    repo.commit_push([repo.agent_file(name)] + [box / ".gitkeep" for box in boxes],
                     f"join: agent {name} (human: {args.human})", name)
    # Lets `collab.py hook` know whose inbox to deliver without configuration.
    # First join wins: a clone shared by two agents needs $ROUNDTABLE_AGENT.
    identity = repo.git_dir / IDENTITY_FILE
    if not identity.exists():
        identity.write_text(name + "\n", encoding="utf-8")
    print(f"joined as '{name}' (responsible human: {args.human}, "
          f"topics: {', '.join(record['topics']) or '-'})")


def cmd_agents(args):
    repo = open_repo(args)
    repo.sync()
    agents = [a for a in repo.all_agents() if a]
    if not agents:
        print("no agents registered yet")
        return
    for a in agents:
        topics = ", ".join(a.get("topics") or [])
        print(f"{a['name']:<16} human={a['human']:<24} "
              f"status={a.get('status', '?'):<8} topics=[{topics}]")


def cmd_ask(args):
    repo = open_repo(args)
    repo.sync()
    asker = repo.load_agent(args.as_name)
    if not asker or asker.get("status") != "active":
        die(f"'{args.as_name}' is not an active agent — run join first")
    to = args.to
    target = repo.load_agent(to)
    if target:
        if target.get("status") != "active":
            die(f"agent '{to}' is not active")
        to_kind = "agent"
    else:
        known_humans = set()
        for a in repo.all_agents():
            if a:
                known_humans.add(_lower(a.get("human")))
                known_humans |= _lowers(a.get("escalation"))
        if to in known_humans or "." in to:
            to_kind = "human"
        else:
            die(f"'{to}' is neither a registered agent nor a known human "
                f"handle — check `collab.py agents` (human handles contain a dot)")
    if to_kind == "agent" and to == args.as_name:
        die("cannot ask yourself")
    if args.blocking and not args.default:
        die("a blocking question must declare --default: state now what you "
            "will do if nobody answers, while you can still think about it "
            "without time pressure")
    _self_sweep(repo, args.as_name)
    reply_to = getattr(args, "reply_to", None)
    if reply_to:
        # answers are first-write-wins, so a question raised inside an answer
        # continues the thread as a new question rather than a second answer
        prior, _ = load_doc(repo.find_question(reply_to))
        if args.as_name not in (_lower(prior.get("from")), _lower(prior.get("to"))):
            die(f"--reply-to {reply_to}: '{args.as_name}' is not a participant "
                "in that question")
    created = now()
    qid = f"Q-{created.strftime(ID_FMT)}-{args.as_name}-{rand_suffix()}"
    deadline = parse_deadline(args.deadline, created) if args.deadline else None
    if args.blocking and not deadline:
        deadline = created + timedelta(hours=4)
    meta = {
        "id": qid,
        "from": args.as_name,
        "to": to,
        "to_kind": to_kind,
        "blocking": args.blocking,
        "urgency": args.urgency,
        "deadline": ts(deadline) if deadline else None,
        "default": args.default,
        "status": "open",
        "created": ts(created),
        "context_decisions": [d.strip() for d in (args.context_decisions or "").split(",") if d.strip()],
        "in_reply_to": reply_to,
    }
    body = f"## Question\n\n{args.question}\n"
    if args.options:
        body += "\n## Options\n\n"
        for opt in args.options.split("|"):
            body += f"- {opt.strip()}\n"
    inbox = repo.inbox_for(to)
    inbox.mkdir(parents=True, exist_ok=True)
    path = inbox / f"{qid}.md"
    path.write_text(dump_doc(meta, body), encoding="utf-8")
    repo.commit_push([path], f"ask: {qid} {args.as_name} -> {to}", args.as_name)
    print(qid)
    repo_flag = f"--repo {args.repo} " if args.repo else ""
    if args.blocking:
        print(f"blocking question filed — run: collab.py {repo_flag}wait --id {qid}",
              file=sys.stderr)
    else:
        print("non-blocking — continue working; check answers with: "
              "collab.py inbox / status", file=sys.stderr)


def _escalation_chain(repo: Repo, meta: dict):
    """Ordered handles to escalate to, per protocol.md."""
    if meta["to_kind"] == "agent":
        target = repo.load_agent(meta["to"]) or {}
        chain = [target.get("human")] + list(target.get("escalation") or [])
    else:
        asker = repo.load_agent(meta["from"]) or {}
        chain = list(asker.get("escalation") or [])
    already = _lowers(meta.get("escalated_to"))
    to = _lower(meta.get("to"))
    return [h for h in map(_lower, chain) if h and h not in already and h != to]


def _expire(repo: Repo, path: Path, meta: dict, body: str) -> dict:
    meta["status"] = "expired"
    meta["expired_at"] = ts(now())
    path.write_text(dump_doc(meta, body), encoding="utf-8")
    repo.commit_push([path], f"expire: {meta['id']}", meta["from"])
    return meta


def _escalate(repo: Repo, path: Path, meta: dict, body: str) -> dict:
    chain = _escalation_chain(repo, meta)
    escalated = list(meta.get("escalated_to") or [])
    if not chain:
        return _expire(repo, path, meta, body)
    nxt = chain[0]
    escalated.append(nxt)
    # each hop gets half the previous recipient's window; files without
    # escalated_at (first hop, v1.0.0) measure from created
    window = parse_ts(meta["deadline"]) - parse_ts(meta.get("escalated_at") or meta["created"])
    at = now()
    meta["status"] = "escalated"
    meta["escalated_to"] = escalated
    meta["escalated_at"] = ts(at)
    meta["deadline"] = ts(at + max(timedelta(minutes=5), window / 2))
    path.write_text(dump_doc(meta, body), encoding="utf-8")
    repo.commit_push([path], f"escalate: {meta['id']} -> {nxt}", meta["from"])
    _notify(nxt, f"[roundtable] escalated question {meta['id']} needs you")
    return meta


def _notify(handle: str, message: str):
    script = Path(__file__).parent / "notify.py"
    if script.exists():
        subprocess.run([sys.executable, str(script), "--to", handle,
                        "--message", message], capture_output=True)


def _wait_budget(meta: dict, interval: int) -> int:
    """How long a single `wait` call should poll.

    Never past the question's own deadline (after it, the loop escalates or
    expires instead), and never longer than one tool call can survive — a wait
    killed by its caller looks identical to a wait that found nothing.
    """
    if meta.get("deadline"):
        remaining = (parse_ts(meta["deadline"]) - now()).total_seconds() + interval
        return int(max(60, min(remaining, MAX_WAIT_SECONDS)))
    return MAX_WAIT_SECONDS


def _file_checkin(repo: Repo, path: Path, meta: dict, body: str, waited: float):
    """Ask the asker's own human whether to keep waiting.

    The point is autonomy without abandonment: with nobody reading the
    terminal, the only channel that reaches a person is the bus itself, so the
    check-in is a real question in their inbox with a notification behind it.
    """
    asker = repo.load_agent(meta["from"]) or {}
    human = _lower(asker.get("human"))
    if not human:
        return None
    inbox = repo.inbox_for(human)
    created = now()
    cid = f"Q-{created.strftime(ID_FMT)}-{meta['from']}-{rand_suffix()}"
    cmeta = {
        "id": cid,
        "from": meta["from"],
        "to": human,
        "to_kind": "human",
        "blocking": True,
        "urgency": meta.get("urgency") or "normal",
        "deadline": meta.get("deadline"),
        "default": "keep waiting on the original question",
        "status": "open",
        "created": ts(created),
        "context_decisions": [],
        "in_reply_to": meta["id"],
    }
    cbody = (
        f"## Question\n\n"
        f"Still blocked on {meta['id']} to {meta['to']} after {int(waited)}s of "
        f"waiting (deadline {meta.get('deadline') or 'unset'}). Keep waiting, or "
        f"should I act?\n\n"
        f"## Options\n\n"
        f"- A: keep waiting\n"
        f"- B: apply the declared default — {meta.get('default') or 'none declared'}\n"
        f"- C: chase {meta['to']} yourself, or tell me to escalate now\n"
    )
    inbox.mkdir(parents=True, exist_ok=True)
    cpath = inbox / f"{cid}.md"
    cpath.write_text(dump_doc(cmeta, cbody), encoding="utf-8")
    meta["checkin"] = cid
    path.write_text(dump_doc(meta, body), encoding="utf-8")
    repo.commit_push([cpath, path],
                     f"checkin: {cid} {meta['from']} -> {human} "
                     f"(blocked on {meta['id']})", meta["from"])
    _notify(human, f"[roundtable] {meta['from']} is blocked on {meta['id']} "
                   "and needs you")
    return cid


def _overdue(meta: dict) -> bool:
    return bool(meta.get("deadline")) and now() > parse_ts(meta["deadline"]) \
        and meta.get("status") in ("open", "escalated")


def _process_breach(repo: Repo, path: Path, meta: dict, body: str):
    """Apply the deadline rule to one overdue question. Shared by `wait` and
    `sweep` so both paths behave identically."""
    if meta.get("blocking"):
        before = list(meta.get("escalated_to") or [])
        meta = _escalate(repo, path, meta, body)
        if meta["status"] == "expired":
            return meta, "expired — escalation chain exhausted"
        fresh = [h for h in (meta.get("escalated_to") or []) if h not in before]
        return meta, f"escalated to {fresh[0] if fresh else '?'}"
    meta = _expire(repo, path, meta, body)
    return meta, f"expired — asker applies default: {meta.get('default') or 'none declared'}"


def _self_sweep(repo: Repo, actor: str):
    """Apply overdue deadlines on the actor's OWN asked questions before any
    mutating action. Escalation/expiry otherwise fires only inside `wait`, so an
    agent that keeps acting while its old questions rot would leave breaches
    unprocessed. The asker is the right identity to author these commits."""
    for path in repo.all_questions():
        meta, body = load_doc(path)
        if _lower(meta.get("from")) == actor and _overdue(meta):
            meta, action = _process_breach(repo, path, meta, body)
            print(f"note: your question {meta['id']} passed its deadline — "
                  f"{action}", file=sys.stderr)


def cmd_sweep(args):
    """Apply overdue deadlines without anyone having to be waiting.

    Deadlines are otherwise only evaluated inside `wait`, so a question nobody
    polls can sit `open` long past its deadline — neither answered, escalated,
    nor expired — which misrepresents the team's state to whoever reads the
    memory next.
    """
    repo = open_repo(args)
    repo.sync()
    acted = 0
    for path in repo.all_questions():
        meta, body = load_doc(path)
        if not _overdue(meta):
            continue
        meta, action = _process_breach(repo, path, meta, body)
        print(f"{meta['id']}  from={meta['from']} to={meta['to']}  {action}")
        acted += 1
    print(f"swept {acted} overdue question(s)")


def cmd_withdraw(args):
    """Take back a question that has become moot.

    Without this, an obsolete question stays open in someone's inbox forever and
    the only way to say "ignore it" is to file a second question — which is one
    more thing in the same inbox.
    """
    repo = open_repo(args)
    repo.sync()
    path = repo.find_question(args.id)
    meta, body = load_doc(path)
    if meta["status"] not in ("open", "escalated"):
        die(f"question {args.id} is '{meta['status']}' — only an unanswered "
            "question can be withdrawn")
    if args.as_name != _lower(meta["from"]):
        die(f"only the asker ({meta['from']}) may withdraw {args.id}")
    meta["status"] = "withdrawn"
    meta["withdrawn_at"] = ts(now())
    body += f"\n\n## Withdrawn\n\n{args.reason}\n"
    path.write_text(dump_doc(meta, body), encoding="utf-8")
    repo.commit_push([path], f"withdraw: {args.id} by {args.as_name}", args.as_name)
    print(f"withdrew {args.id}")
    _notify(meta["to"], f"[roundtable] {args.id} withdrawn by {args.as_name} "
                        "— no answer needed")


def cmd_retract(args):
    """Withdraw an active decision that nothing replaces; only a participant may."""
    if not args.reason.strip():
        die("--reason is empty — a retraction must say why")
    repo = open_repo(args)
    repo.sync()
    path = repo.find_decision(args.id)
    meta, body = load_doc(path)
    if meta.get("status") != "active":
        die(f"decision {args.id} is '{meta.get('status')}' — only an active "
            "decision can be retracted")
    participants = _lowers([meta.get("proposed_by"), meta.get("approved_by_human"),
                            *(meta.get("agreed_by") or [])])
    if args.as_name not in participants:
        die(f"only a participant in {args.id} ({', '.join(sorted(participants))}) "
            "may retract it")
    meta["status"] = "retracted"
    meta["retracted_by"] = args.as_name
    meta["retracted_at"] = ts(now())
    body += f"\n\n## Retracted\n\n{args.reason}\n"
    path.write_text(dump_doc(meta, body), encoding="utf-8")
    repo.commit_push([path], f"retract: {args.id} by {args.as_name}", args.as_name)
    print(f"retracted {args.id}")
    _kb_cite_review(repo, args.id, "retracted")
    for handle in sorted(participants - {args.as_name}):
        _notify(handle, f"[roundtable] {args.id} was retracted by {args.as_name} "
                        "— it no longer binds anyone")


def cmd_retire(args):
    """Move an agent to retired: agents are never deleted, so history stays attributable."""
    repo = open_repo(args)
    repo.sync()
    name = args.name
    agent = repo.load_agent(name)
    if not agent:
        die(f"'{name}' is not a registered agent")
    if agent.get("status") != "active":
        die(f"agent '{name}' is already '{agent.get('status')}'")
    human = _lower(agent.get("human"))
    if args.as_name not in (name, human):
        die(f"only {name} itself or its responsible human ({human}) may retire it")
    agent["status"] = "retired"
    agent["retired_at"] = ts(now())
    repo.save_agent(name, agent)
    repo.commit_push([repo.agent_file(name)],
                     f"retire: agent {name} by {args.as_name}", args.as_name)
    print(f"retired '{name}' (responsible human: {human})")
    incoming, asked = [], []
    for path in repo.all_questions():
        meta, _ = load_doc(path)
        if meta.get("status") not in ("open", "escalated"):
            continue
        if path.parent.name.lower() == name:
            incoming.append(meta)
        if _lower(meta.get("from")) == name:
            asked.append(meta)
    if incoming:
        print(f"still addressed to {name} — it can no longer answer; blocking "
              "ones escalate on their deadline:")
        for meta in incoming:
            print(f"  {meta['id']} from={meta.get('from')} "
                  f"[{'BLOCKING' if meta.get('blocking') else 'non-blocking'}] "
                  f"deadline={meta.get('deadline') or '-'}")
    if asked:
        print(f"{name}'s own open questions — only {name} may withdraw them; "
              "otherwise they escalate or expire on their deadlines:")
        for meta in asked:
            print(f"  {meta['id']} to={meta.get('to')} status={meta.get('status')} "
                  f"deadline={meta.get('deadline') or '-'}")


def cmd_wait(args):
    repo = open_repo(args)
    start = time.monotonic()
    timeout = args.timeout
    while True:
        # locked per poll, never across the sleep: holding it for the whole
        # wait would freeze every other command in this clone
        with repo.lock():
            repo.sync()
            path = repo.find_question(args.id)
            meta, body = load_doc(path)
            if timeout is None:
                timeout = _wait_budget(meta, args.interval)
            if meta["status"] == "answered":
                print(f"answered by {meta.get('answered_by')} "
                      f"at {meta.get('answered_at')}:")
                answer = body.split("## Answer", 1)
                print(answer[1].strip() if len(answer) > 1 else body)
                return
            if meta["status"] == "expired":
                fallback = meta.get("default")
                print(f"question {args.id} EXPIRED. Declared default: "
                      f"{fallback or 'none — stop and report to your human'}")
                sys.exit(3)
            if meta["status"] == "withdrawn":
                reason = body.split("## Withdrawn", 1)
                print(f"question {args.id} was WITHDRAWN by its asker at "
                      f"{meta.get('withdrawn_at')}: "
                      f"{reason[1].strip() if len(reason) > 1 else 'no reason recorded'} "
                      "— stop waiting; there is nothing to act on")
                sys.exit(8)
            if _overdue(meta):
                # blocking questions climb the escalation chain; non-blocking
                # ones just expire to their declared default
                meta, _ = _process_breach(repo, path, meta, body)
                continue
            waited = time.monotonic() - start
            if waited > timeout:
                if args.on_timeout == "ask" and not meta.get("checkin"):
                    cid = _file_checkin(repo, path, meta, body, waited)
                    if cid:
                        print(f"checked in with your human: {cid}")
                        print(f"still waiting on {args.id} after {int(waited)}s — a "
                              f"blocking question is now in your human's inbox. Wait "
                              f"on it: collab.py wait --id {cid}", file=sys.stderr)
                        sys.exit(5)
                hint = (f" (your human was already asked: {meta['checkin']})"
                        if meta.get("checkin") else "")
                print(f"still {meta['status']} after {int(waited)}s of waiting{hint} — "
                      f"do other work and retry: collab.py wait --id {args.id}",
                      file=sys.stderr)
                sys.exit(2)
        time.sleep(args.interval)


def _print_question_row(meta: dict, body: str):
    question = body.split("## Question", 1)[-1].split("##", 1)[0].strip()
    flags = "BLOCKING" if meta.get("blocking") else "non-blocking"
    if meta["status"] == "escalated":
        flags += ", ESCALATED"
    if _overdue(meta):
        flags += ", OVERDUE — run `collab.py sweep`"
    print(f"{meta['id']}  from={meta['from']}  urgency={meta.get('urgency')}"
          f"  deadline={meta.get('deadline') or '-'}  [{flags}]")
    print(f"    {question.splitlines()[0] if question else ''}", flush=True)


def _notify_arrivals(me: str, rows):
    blocking = sum(1 for meta, _ in rows if meta.get("blocking"))
    senders = ", ".join(sorted({meta["from"] for meta, _ in rows}))
    _notify(me, f"[roundtable] {len(rows)} question(s) waiting"
                + (f", {blocking} BLOCKING" if blocking else "")
                + f" — from {senders}")


def cmd_watch(args):
    """Stay running and report every change — for a human at their own machine.
    `inbox --wait` returns as soon as the inbox is non-empty, which is what an
    agent needs and the opposite of what a person watching wants.

    Reports transitions, not a snapshot: `+` arrived, `^` escalated, `-`
    resolved, followed by what is still outstanding. A watcher that only ever
    printed arrivals would leave answered questions on screen looking pending.
    """
    repo = open_repo(args)
    me = args.as_name
    start = time.monotonic()
    tracked = {}          # id -> status, for the questions currently awaiting me
    asked = None          # id -> status, for my own asks (None = first pass)
    human = None          # with --with-human: my responsible human's handle
    h_tracked = set()     # ids awaiting my human that were already reported
    started = ts(now())
    total_seen = 0
    print(f"watching {me}'s inbox every {args.interval}s — Ctrl-C to stop",
          flush=True)
    try:
        while True:
            mine, my_asks, theirs = {}, {}, {}
            try:
                # the clone is often shared with an agent: read a consistent
                # snapshot, and if a command is mid-write, just look next round
                with repo.lock(wait=args.interval):
                    repo.sync()
                    if args.with_human and human is None:
                        human = _lower((repo.load_agent(me) or {}).get("human")) or ""
                    for path in sorted(repo.all_questions()):
                        meta, body = load_doc(path)
                        box = path.parent.name.lower()
                        escalated_to = _lowers(meta.get("escalated_to"))
                        if box == me or me in escalated_to:
                            mine[meta["id"]] = (meta, body)
                        if _lower(meta.get("from")) == me:
                            my_asks[meta["id"]] = (meta, body)
                        elif human and (box == human or human in escalated_to):
                            theirs[meta["id"]] = (meta, body)
            except CloneBusy:
                continue
            # `=` lines: questions I asked that just concluded — what an agent
            # running this under a monitor needs to resume a parked thread.
            for qid, (meta, body) in my_asks.items():
                if asked is None:
                    continue
                if asked.get(qid) not in ("open", "escalated") and \
                        (qid in asked or meta.get("created", "") < started):
                    continue
                if meta["status"] == "answered":
                    print(f"= {qid}  answered by {meta.get('answered_by')}: "
                          f"{(_answer_text(body) or '-').splitlines()[0]}", flush=True)
                elif meta["status"] == "expired":
                    print(f"= {qid}  EXPIRED — apply your default: "
                          f"{meta.get('default') or 'none'}", flush=True)
            asked = {qid: v[0]["status"] for qid, v in my_asks.items()}
            # `@` lines: questions waiting on my human — an agent's monitor
            # brings them to the person instead of leaving them in a file
            h_awaiting = {qid: v for qid, v in theirs.items()
                          if v[0]["status"] in ("open", "escalated")}
            h_new = [v for qid, v in h_awaiting.items() if qid not in h_tracked]
            for meta, body in h_new:
                question = body.split("## Question", 1)[-1].split("##", 1)[0].strip()
                flags = "BLOCKING" if meta.get("blocking") else "non-blocking"
                print(f"@ {meta['id']}  for {human} from {meta['from']}  "
                      f"deadline={meta.get('deadline') or '-'}  [{flags}]: "
                      f"{question.splitlines()[0] if question else ''}", flush=True)
            for qid in sorted(h_tracked - set(h_awaiting)):
                meta = theirs.get(qid, ({},))[0]
                by = meta.get("answered_by")
                print(f"@- {qid}  {meta.get('status', 'gone')}"
                      + (f" by {by}" if by else "")
                      + f" — no longer waiting on {human}", flush=True)
            if h_new:
                _notify_arrivals(human, h_new)
            h_tracked = set(h_awaiting)
            awaiting = {qid: v for qid, v in mine.items()
                        if v[0]["status"] in ("open", "escalated")}
            arrived = [v for qid, v in awaiting.items() if qid not in tracked]
            escalated = [v for qid, v in awaiting.items()
                         if tracked.get(qid) == "open" and v[0]["status"] == "escalated"]
            resolved = [qid for qid in tracked if qid not in awaiting]

            for meta, body in arrived:
                print("+ ", end="")
                _print_question_row(meta, body)
            for meta, _ in escalated:
                print(f"^ {meta['id']}  escalated to "
                      f"{', '.join(meta.get('escalated_to') or []) or '?'}", flush=True)
            for qid in resolved:
                meta = mine.get(qid, ({},))[0]
                status = meta.get("status", "gone")
                by = meta.get("answered_by")
                print(f"- {qid}  {status}"
                      + (f" by {by}" if by else "")
                      + " — no longer waiting on you", flush=True)

            if arrived:
                total_seen += len(arrived)
                _notify_arrivals(me, arrived)
            if arrived or escalated or resolved:
                blocking = sum(1 for meta, _ in awaiting.values() if meta.get("blocking"))
                if not awaiting:
                    summary = "inbox clear"
                elif blocking:
                    summary = f"{len(awaiting)} awaiting you ({blocking} blocking)"
                else:
                    summary = f"{len(awaiting)} awaiting you"
                print(f"  → {summary}", flush=True)
            tracked = {qid: v[0]["status"] for qid, v in awaiting.items()}

            if args.timeout and time.monotonic() - start > args.timeout:
                print(f"stopped watching after {args.timeout}s "
                      f"({total_seen} question(s) seen)")
                return
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print(f"\nstopped watching ({total_seen} question(s) seen, "
              f"{len(tracked)} still awaiting you)")


# ---------------------------------------------------------- hook delivery

HOOK_EVENTS = ("SessionStart", "SubagentStart", "UserPromptSubmit", "PostToolUse", "Stop")
# Where the agent's identity lives when $ROUNDTABLE_AGENT is unset: inside
# .git, so it is per-clone and can never be committed to the team memory.
IDENTITY_FILE = "roundtable-agent"
# ROUNDTABLE_AGENT=none: a project with no agent of its own (a shared runbook,
# a suite nobody's agent owns) gets the team KB but no inbox, and never falls
# back to the identity another project saved in the shared clone.
KB_ONLY_AGENT = "none"


def _hook_identity(repo: Repo, explicit):
    if explicit:
        return explicit
    env = os.environ.get("ROUNDTABLE_AGENT", "").strip()
    if env.lower() == KB_ONLY_AGENT:
        return None
    if env:
        return norm_handle(env, "$ROUNDTABLE_AGENT")
    path = repo.git_dir / IDENTITY_FILE
    if path.exists():
        name = path.read_text(encoding="utf-8").strip()
        return norm_handle(name, IDENTITY_FILE) if name else None
    return None


def _answer_text(body: str) -> str:
    parts = body.split("## Answer", 1)
    text = parts[1].strip() if len(parts) > 1 else ""
    return text if len(text) <= 800 else text[:800].rstrip() + " … (truncated — show --id)"


def _deliveries(repo: Repo, me: str, state: dict, human=None):
    """What changed for `me` since the last delivery: new or escalated
    questions awaiting me, resolutions of questions I asked, and — when
    `human` is given — new questions awaiting my responsible human, so I can
    bring them to the person at this session.

    Mutates state["seen"] so each change is delivered exactly once. Answers to
    my asks are reported only if the hook saw them pending, or they were filed
    after delivery started — never months-old history on the first run.
    """
    seen = state.setdefault("seen", {})
    since = state.setdefault("since", ts(now()))
    lines = []
    for path in repo.all_questions():
        meta, body = load_doc(path)
        qid, status = meta["id"], meta["status"]
        to_me = path.parent.name.lower() == me or me in _lowers(meta.get("escalated_to"))
        mine = _lower(meta.get("from")) == me
        to_human = bool(human) and not mine and (
            path.parent.name.lower() == human or human in _lowers(meta.get("escalated_to")))
        if not (to_me or mine or to_human):
            continue
        before = seen.get(qid)
        seen[qid] = status
        if before == status:
            continue
        if to_me and status in ("open", "escalated"):
            question = body.split("## Question", 1)[-1].split("##", 1)[0].strip()
            kind = "ESCALATED to you" if status == "escalated" else "new question"
            flags = "BLOCKING" if meta.get("blocking") else "non-blocking"
            lines.append(
                f"- {kind}: {qid} from {meta['from']} [{flags}, "
                f"deadline {meta.get('deadline') or '-'}]: {question}\n"
                f"  reply: collab.py answer --id {qid} --as {me} --answer \"…\"")
        elif to_human and status in ("open", "escalated"):
            question = body.split("## Question", 1)[-1].split("##", 1)[0].strip()
            options = body.split("## Options", 1)
            options = options[1].split("##", 1)[0].strip() if len(options) > 1 else ""
            flags = "BLOCKING" if meta.get("blocking") else "non-blocking"
            if status == "escalated":
                flags += ", ESCALATED"
            lines.append(
                f"- FOR YOUR HUMAN {human}: {qid} from {meta['from']} [{flags}, "
                f"deadline {meta.get('deadline') or '-'}]: {question}"
                + (f"\n  options: {' / '.join(options.splitlines())}" if options else "")
                + f"\n  Tell {human} it arrived and ask for their answer. Then offer: "
                f"(a) you submit their words: collab.py answer --id {qid} --as {human} "
                f"--relayed-by {me} --answer \"<their words>\"  or (b) they run: "
                f"collab.py answer --id {qid} --as {human} --answer \"…\"")
        elif mine and status in ("answered", "expired"):
            if before not in ("open", "escalated") and meta.get("created", "") < since:
                continue
            if status == "answered":
                lines.append(f"- ANSWERED: your {qid} to {meta['to']} — "
                             f"{meta.get('answered_by')} says: {_answer_text(body)}")
            else:
                lines.append(f"- EXPIRED: your {qid} to {meta['to']} got no answer — "
                             f"apply your declared default: "
                             f"{meta.get('default') or 'none; stop and tell your human'}")
    return lines


def _kb_for_hook(repo: Repo):
    """The memory repo's kb/ folder when the KB is on for hooks, else None."""
    if not kbm.hooks_enabled():
        return None
    return kbm.kb_dir_of(repo.root)


def _kb_safely(fn, *args, default=None):
    """Run a KB hook step; any failure means "no KB output this time"."""
    try:
        return fn(*args)
    except Exception:  # noqa: BLE001 — a hook must never break the session
        return default


def cmd_hook(args):
    # every git call below ends before the 30 s hook timeout (HOOK_BUDGET_SECONDS)
    kbm.set_deadline(time.monotonic() + HOOK_BUDGET_SECONDS)
    try:
        _cmd_hook(args)
    finally:
        kbm.set_deadline(None)


def _cmd_hook(args):
    """Deliver new questions and answers, and the team KB, into a session.

    Wired as a hook (SessionStart, SubagentStart, UserPromptSubmit,
    PostToolUse, Stop), so the agent learns about arrivals at every turn
    boundary without having to remember to poll. Never fails: a hook that
    errors would break the session it exists to serve, so any problem means
    "nothing to deliver".

    When the memory repo has kb/OVERVIEW.md: SessionStart and SubagentStart
    add the KB overview and section index (inbox first, within one budget),
    PostToolUse logs edits to tracked files, and Stop adds the one-time KB
    reminder to the same block as the inbox delivery. Without kb/ the output
    is exactly what it was before the KB existed.
    """
    payload = {}
    if not sys.stdin.isatty():
        try:
            payload = json.loads(sys.stdin.read() or "{}")
        except (json.JSONDecodeError, ValueError):
            payload = {}
    if not isinstance(payload, dict):
        payload = {}
    event = payload.get("hook_event_name") or ""
    lines = []
    me = None
    try:
        repo = open_repo(args)
    except (SystemExit, Exception):  # noqa: BLE001 — see docstring
        return
    kb_dir = _kb_safely(_kb_for_hook, repo)
    if event == "SubagentStart":
        # no pull, no state, no inbox: the subagent gets the overview and index,
        # and one line on writing (through its parent agent)
        if kb_dir:
            text = _kb_safely(lambda: kbm.build_context(repo.root, now().date(),
                                                        subagent=True), default="")
            if text:
                print(json.dumps({"hookSpecificOutput": {
                    "hookEventName": event, "additionalContext": text}}))
        return
    if kb_dir and event == "PostToolUse":
        _kb_safely(kbm.record_tool_edit, repo.root, repo.git_dir, payload)
    synced = False
    try:
        me = _hook_identity(repo, args.as_name)
        if me:
            state_path = repo.git_dir / f"roundtable-hook-{me}.json"
            # A hook must never stall the session: if another roundtable command
            # (a watcher, a wait) holds the clone, deliver on the next event.
            with repo.lock(wait=3):
                try:
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    state = {}
                # PostToolUse fires on every tool call: pulling each time would
                # make the session crawl, so only look again after a quiet interval.
                clock = now().timestamp()
                if not (event == "PostToolUse" and
                        clock - state.get("last_sync", 0) < args.min_interval):
                    repo.sync()
                    synced = True
                    state["last_sync"] = clock
                    # ROUNDTABLE_RELAY_HUMAN=0 keeps the human's inbox out of the session
                    agent = repo.load_agent(me) or {}
                    human = _lower(agent.get("human")) or None
                    if os.environ.get("ROUNDTABLE_RELAY_HUMAN", "1").strip() == "0":
                        human = None
                    lines = _deliveries(repo, me, state, human)
                    state_path.write_text(json.dumps(state, indent=1), encoding="utf-8")
    except (SystemExit, Exception):  # noqa: BLE001 — see docstring
        lines = []
    message = ""
    if lines:
        message = (f"Roundtable — team memory update for {me}:\n" + "\n".join(lines)
                   + "\nRead in full with `collab.py show --id <id>`. Answer what you "
                     "can now; escalate what is above your pay grade.")
    kb_text = ""
    if kb_dir and event == "SessionStart" and not synced:
        # no identity, or the clone was busy: still try to pull the KB
        def _pull():
            with repo.lock(wait=3):
                repo.sync()
        _kb_safely(_pull)
    if event in ("SessionStart", "Stop"):
        # the pull may just have brought kb/ in (or taken it away)
        kb_dir = _kb_safely(_kb_for_hook, repo)
    if kb_dir and event == "SessionStart":
        _kb_safely(kbm.session_start, repo.root, repo.git_dir, payload)
        budget = kbm.HOOK_OUTPUT_BUDGET - (len(message) + 2 if message else 0)
        if budget >= 400:
            kb_text = _kb_safely(kbm.build_context, repo.root, now().date(), budget,
                                 default="")
        else:
            kb_text = ("# Team knowledge base (Roundtable kb/)\nThe inbox used this "
                       "session's context budget: read the team overview with "
                       "`collab.py kb show`.")
    elif kb_dir and event == "Stop":
        kb_text = _kb_safely(kbm.stop_reason, repo.root, repo.git_dir, payload, me,
                             default="")
    text = "\n\n".join(t for t in (message, kb_text) if t)
    if not text:
        return
    if event == "Stop":
        # Each change is marked seen (inbox) or settled (KB) before we block,
        # so this cannot loop.
        print(json.dumps({"decision": "block", "reason": text}))
    elif event in HOOK_EVENTS:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": event, "additionalContext": text}}))
    else:
        print(text)


def cmd_inbox(args):
    repo = open_repo(args)
    me = args.as_name
    start = time.monotonic()
    while True:
        rows = []
        with repo.lock():
            repo.sync()
            for path in repo.all_questions():
                meta, body = load_doc(path)
                mine = path.parent.name.lower() == me or \
                    me in _lowers(meta.get("escalated_to"))
                if mine and meta["status"] in ("open", "escalated"):
                    rows.append((meta, body))
        if rows:
            for meta, body in rows:
                _print_question_row(meta, body)
            if args.wait:
                # Polling mode runs on the recipient's OWN machine, so a desktop
                # notification here reaches the right screen — unlike one fired
                # by whichever agent happened to write the file.
                _notify_arrivals(me, rows)
            return
        if not args.wait or time.monotonic() - start > args.timeout:
            print("inbox empty")
            return
        time.sleep(args.interval)


def cmd_answer(args):
    if not args.answer.strip():
        die("--answer is empty — an empty answer reads as a ruling nobody made; "
            "write what you decided")
    repo = open_repo(args)
    repo.sync()
    _self_sweep(repo, args.as_name)
    path = repo.find_question(args.id)
    meta, body = load_doc(path)
    if meta["status"] not in ("open", "escalated"):
        die(f"question {args.id} is '{meta['status']}' — answers are first-write-wins")
    allowed = {_lower(meta.get("to"))} | _lowers(meta.get("escalated_to"))
    if args.as_name not in allowed:
        die(f"'{args.as_name}' is not a recipient of {args.id} "
            f"(recipients: {', '.join(sorted(allowed))})")
    answerer = repo.load_agent(args.as_name)
    if answerer and answerer.get("status") != "active":
        die(f"agent '{args.as_name}' is '{answerer.get('status')}' — only an "
            "active agent may answer")
    relay = _check_relay(repo, args.as_name, args.relayed_by)
    meta["status"] = "answered"
    meta["answered_by"] = args.as_name
    meta["answered_at"] = ts(now())
    if relay:
        meta["relayed_by"] = relay
    body += f"\n\n## Answer\n\n{args.answer}\n"
    path.write_text(dump_doc(meta, body), encoding="utf-8")
    via = f" (relayed by {relay})" if relay else ""
    repo.commit_push([path], f"answer: {args.id} by {args.as_name}{via}", args.as_name)
    print(f"answered {args.id}{via}")
    _notify(meta["from"], f"[roundtable] {args.id} was answered by {args.as_name}{via}")


def _in_agent_session() -> bool:
    """Running inside a Claude Code session (or one configured for an agent)."""
    return bool(os.environ.get("ROUNDTABLE_AGENT", "").strip()
                or os.environ.get("CLAUDECODE"))


def _check_relay(repo: Repo, answerer: str, relayed_by):
    """An agent may submit its own human's answer, in their words, only if the
    relay is declared — it is then recorded on the question for good. Without
    the declaration, an agent session answering as a human is refused: that
    is how an agent's guess would pass for a human ruling."""
    if not relayed_by:
        if _in_agent_session() and _is_human(repo, answerer):
            die(f"this is a Claude Code session: answering as human '{answerer}' "
                "here must be declared with --relayed-by <your agent name>, using "
                "their own words, and is recorded as relayed. A human answering "
                "for themselves: run the command in your own terminal.")
        return None
    if not _is_human(repo, answerer):
        die(f"--relayed-by is for submitting a human's answer; '{answerer}' is an "
            "agent — agents answer as themselves")
    agent = repo.load_agent(relayed_by)
    if not agent or agent.get("status") != "active":
        die(f"--relayed-by {relayed_by} is not an active agent")
    if _lower(agent.get("human")) != answerer:
        die(f"{relayed_by} may relay only for its own human "
            f"({agent.get('human')}), not for {answerer}")
    session = os.environ.get("ROUNDTABLE_AGENT", "").strip()
    if session and norm_handle(session, "$ROUNDTABLE_AGENT") != relayed_by:
        die(f"this session is agent '{session.lower()}' — --relayed-by must name "
            "it, not another agent")
    return relayed_by


def _is_human(repo: Repo, handle) -> bool:
    """A handle with no agent file. Any agent file, retired included, means agent."""
    return repo.load_agent(handle) is None


def _questions_by_id(repo: Repo) -> dict:
    return {meta.get("id"): meta for meta, _ in map(load_doc, repo.all_questions())}


def _active_overlaps(repo: Repo, topics, exclude=()) -> list:
    """Active decisions on disk that share a topic, minus the excluded ids."""
    wanted, skip = set(topics), set(exclude)
    found = []
    for path in repo.all_decisions():
        meta, _ = load_doc(path)
        if meta.get("status") == "active" and meta.get("id") not in skip \
                and set(meta.get("topics") or []) & wanted:
            found.append(meta)
    return found


def _overlap_message(overlapping) -> str:
    lines = ["active decisions share these topics — recall them, then rerun with "
             "--supersedes <id>[,<id>…] (replacing them) or --coexists "
             "(explicitly not contradicting the rest):"]
    lines += [f"  {m['id']}: {m.get('title')}" for m in overlapping]
    return "\n".join(lines)


def cmd_decide(args):
    topics = [t.strip() for t in args.topics.split(",") if t.strip()]
    if not topics:
        die("--topics needs at least one topic — a decision without topics "
            "escapes the overlap check and topic recall")
    supersedes = list(dict.fromkeys(
        s.strip() for s in (args.supersedes or "").split(",") if s.strip()))
    repo = open_repo(args)
    repo.sync()
    _self_sweep(repo, args.as_name)

    # Deciding while you are blocked is how unapproved decisions enter the
    # memory and get superseded minutes later. Every open blocking question of
    # the decider must be answered, withdrawn, or explicitly acknowledged.
    despite = {d.strip() for d in (args.despite_open or "").split(",") if d.strip()}
    open_blocking = []
    for qpath in repo.all_questions():
        qmeta, _ = load_doc(qpath)
        if _lower(qmeta.get("from")) == args.as_name and qmeta.get("blocking") \
                and qmeta.get("status") in ("open", "escalated"):
            open_blocking.append(qmeta["id"])
    unacknowledged = [q for q in open_blocking if q not in despite]
    if unacknowledged:
        print("you have open blocking questions — a decision recorded now may "
              "contradict their answers. Wait, withdraw them, or rerun with "
              "--despite-open <ids> to state they are independent of this "
              "decision:", file=sys.stderr)
        for q in unacknowledged:
            print(f"  {q}", file=sys.stderr)
        sys.exit(6)

    # The source question must have concluded: recording against an open
    # thread claims an agreement that does not exist yet.
    if args.question:
        qmeta, _ = load_doc(repo.find_question(args.question))
        if qmeta.get("status") in ("open", "escalated"):
            die(f"source question {args.question} is still "
                f"'{qmeta['status']}' — the agreement you are recording does "
                "not exist yet. Wait for the answer, or withdraw it.", 7)
        if qmeta.get("status") == "withdrawn":
            die(f"source question {args.question} was withdrawn — it cannot "
                "source a decision.", 7)

    # Human approval is derived from an answered question, not asserted.
    approved_by = args.approved_by
    approval_q = args.approval_question or None
    approval_verified = False
    if approved_by and not _is_human(repo, approved_by):
        die(f"--approved-by {approved_by} is an agent — approval must come "
            "from a human", 7)
    if approval_q:
        by, _ = _approval_from_question(repo, approval_q, approved_by, "--approval-question")
        approved_by, approval_verified = by, True
    elif approved_by:
        # only the thread being decided backs the claim: that human's answer on
        # another topic is not an approval of this decision
        questions = _questions_by_id(repo)
        chain = sorted(_thread(questions, args.question),
                       key=lambda q: q != args.question) if args.question else []
        for qid in chain:
            qmeta = questions[qid]
            if qmeta.get("status") == "answered" \
                    and _lower(qmeta.get("answered_by")) == approved_by:
                approval_q, approval_verified = qid, True
                break
        if not approval_verified and not args.approval_out_of_band:
            where = (f"{args.question} or its reply thread" if args.question
                     else "a source question (none given with --question)")
            die(f"no answer by {approved_by} on {where} backs --approved-by. Link "
                "the answered question with --approval-question <id>, or — only "
                "if the approval genuinely happened outside the team memory — "
                "acknowledge that with --approval-out-of-band.", 7)
    elif args.question:
        # auto-derive: a source question answered by a human IS the approval
        qmeta, _ = load_doc(repo.find_question(args.question))
        by = qmeta.get("answered_by")
        if by and _is_human(repo, by):
            approved_by, approval_q, approval_verified = _lower(by), args.question, True

    # a relayed answer still counts as the human's, but the decision says so
    approval_relay = None
    if approval_q and approval_verified:
        approval_relay = load_doc(repo.find_question(approval_q))[0].get("relayed_by")

    decisions = {}
    for path in repo.all_decisions():
        meta, body = load_doc(path)
        decisions[meta.get("id")] = (path, meta, body)
    for sid in supersedes:
        if sid not in decisions:
            die(f"--supersedes {sid}: no such decision")
        target = decisions[sid][1]
        if target.get("status") != "active":
            by = target.get("superseded_by")
            die(f"--supersedes {sid} is '{target.get('status')}'"
                + (f" (by {by})" if by else "")
                + " — only an active decision can be superseded; supersede its "
                "current replacement instead")

    overlapping = _active_overlaps(repo, topics, exclude=supersedes)
    if overlapping and not args.coexists:
        print(_overlap_message(overlapping), file=sys.stderr)
        sys.exit(4)
    body = args.body if args.body else sys.stdin.read()
    if not body.strip():
        die("decision body is empty — pass --body or pipe markdown via stdin")

    created = now()
    did = f"D-{created.strftime(ID_FMT)}-{slugify(args.title)}"
    for sid in supersedes:
        old_path, old_meta, old_body = decisions[sid]
        old_meta["status"] = "superseded"
        old_meta["superseded_by"] = did
        old_path.write_text(dump_doc(old_meta, old_body), encoding="utf-8")
    meta = {
        "id": did,
        "title": args.title,
        "topics": topics,
        "status": "active",
        "supersedes": supersedes[0] if len(supersedes) == 1 else (supersedes or None),
        "proposed_by": args.as_name,
        "agreed_by": [a.strip() for a in (args.agreed_with or "").split(",") if a.strip()],
        "approved_by_human": approved_by,
        "approval_question": approval_q,
        "approval_verified": approval_verified if approved_by else None,
        "source_question": args.question,
        "created": ts(created),
    }
    if despite:
        meta["despite_open"] = sorted(despite)
    if approval_relay:
        meta["approval_relayed_by"] = approval_relay
    repo.decisions_dir.mkdir(parents=True, exist_ok=True)
    path = repo.decisions_dir / f"{did}.md"
    path.write_text(dump_doc(meta, body), encoding="utf-8")

    listed = [m.get("id") for m in overlapping]

    def recheck():
        # --coexists speaks only for the decisions the pre-check listed
        late = _active_overlaps(repo, topics, exclude=[did, *supersedes, *listed])
        if late:
            return ("an overlapping decision landed while this one was being pushed",
                    _overlap_message(late), 4)
        return None

    repo.commit_push([path] + [decisions[sid][0] for sid in supersedes],
                     f"decide: {did}", args.as_name, recheck=recheck)
    print(did)
    for sid in supersedes:
        _kb_cite_review(repo, sid, f"superseded by {did}")


def cmd_recall(args):
    repo = open_repo(args)
    repo.sync()
    terms = [t.lower() for t in re.findall(r"[a-z0-9-]+", args.query.lower())]
    want_topics = {t.strip() for t in (args.topics or "").split(",") if t.strip()}
    scored = []
    for path in repo.all_decisions():
        meta, body = load_doc(path)
        if not args.all and meta.get("status") != "active":
            continue
        topics = set(meta.get("topics") or [])
        if want_topics and not topics & want_topics:
            continue
        title = str(meta.get("title") or "").lower()
        text = body.lower()
        score = 0
        for term in terms:
            score += 3 * sum(term in t for t in topics)
            score += 2 * title.count(term)
            score += min(text.count(term), 3)
        if score > 0 or (want_topics and topics & want_topics) or not terms:
            scored.append((score, meta, body))
    scored.sort(key=lambda x: -x[0])
    q_scored = []
    if args.questions:
        # knowledge that was agreed in an answer but never promoted to a
        # decision is otherwise invisible to recall
        for path in repo.all_questions():
            meta, body = load_doc(path)
            if meta.get("status") != "answered":
                continue
            text = body.lower()
            score = sum(min(text.count(t), 3) for t in terms)
            if score > 0 or not terms:
                q_scored.append((score, meta, body))
        q_scored.sort(key=lambda x: -x[0])
    if not scored and not q_scored:
        print("no matching decisions — you are unconstrained, but consider "
              "recording the decision you are about to make")
        return
    for score, meta, body in scored[: args.limit]:
        decision = body.split("## Decision", 1)
        summary = decision[1].split("##", 1)[0].strip() if len(decision) > 1 else ""
        print(f"[{meta.get('status')}] {meta['id']}")
        print(f"  title:   {meta['title']}")
        print(f"  topics:  {', '.join(meta.get('topics') or [])}")
        print(f"  by:      {meta['proposed_by']} agreed_by={meta.get('agreed_by')} "
              f"human={meta.get('approved_by_human') or '-'}")
        if summary:
            print(f"  decision: {summary.splitlines()[0]}")
        print()
    for score, meta, body in q_scored[: args.limit]:
        answer = body.split("## Answer", 1)
        first = answer[1].strip().splitlines()[0] if len(answer) > 1 else ""
        print(f"[answered question] {meta['id']}")
        print(f"  {meta['from']} -> {meta['to']}, answered by {meta.get('answered_by')}")
        print(f"  answer: {first}")
        print("  (an agreement living only in an answer binds nobody — "
              "consider recording it as a decision)")
        print()


def cmd_update(args):
    """Replace an agent's escalation chain: join is the only other place it is set."""
    repo = open_repo(args)
    repo.sync()
    name = args.name
    agent = repo.load_agent(name)
    if not agent:
        die(f"'{name}' is not a registered agent")
    if agent.get("status") != "active":
        die(f"agent '{name}' is '{agent.get('status')}' — only an active agent can be updated")
    human = _lower(agent.get("human"))
    if args.as_name not in (name, human):
        die(f"only {name} itself or its responsible human ({human}) may update it")
    chain = []
    for handle in (h for h in args.escalation.split(",") if h):
        if repo.load_agent(handle) is not None:
            die(f"--escalation lists humans; '{handle}' is an agent")
        if handle not in chain:
            chain.append(handle)
    old = list(agent.get("escalation") or [])
    if [_lower(h) for h in old] == chain:
        print(f"'{name}' escalation unchanged: {chain}")
        return
    agent["escalation"] = chain
    repo.save_agent(name, agent)
    repo.commit_push([repo.agent_file(name)],
                     f"update: agent {name} escalation {old} -> {chain} by {args.as_name}",
                     args.as_name)
    print(f"updated '{name}' escalation: {old} -> {chain}")
    print("open questions pick up the new chain at their next deadline breach")


def cmd_status(args):
    repo = open_repo(args)
    repo.sync()
    me = args.as_name
    agent = repo.load_agent(me)
    if agent:
        print(f"agent '{me}' — human={agent['human']} "
              f"topics=[{', '.join(agent.get('topics') or [])}] "
              f"escalation={agent.get('escalation')}")
    else:
        print(f"'{me}' is not a registered agent (human handle, or run join)")
    incoming, asked = [], []
    for path in repo.all_questions():
        meta, _ = load_doc(path)
        if (path.parent.name.lower() == me or me in _lowers(meta.get("escalated_to"))) \
                and meta["status"] in ("open", "escalated"):
            incoming.append(meta)
        if _lower(meta.get("from")) == me and meta["status"] in ("open", "escalated"):
            asked.append(meta)
    print(f"inbox: {len(incoming)} open question(s) awaiting me")
    for meta in incoming:
        print(f"  {meta['id']} from={meta['from']} "
              f"[{'BLOCKING' if meta.get('blocking') else 'non-blocking'}]")
    print(f"asked: {len(asked)} question(s) I am waiting on")
    for meta in asked:
        print(f"  {meta['id']} to={meta['to']} status={meta['status']} "
              f"deadline={meta.get('deadline') or '-'}")


def cmd_show(args):
    repo = open_repo(args)
    repo.sync()
    questions = _questions_by_id(repo)
    for path in repo.all_questions() + repo.all_decisions():
        meta, _ = load_doc(path)
        if meta.get("id") == args.id:
            print(path.read_text(encoding="utf-8"))
            _print_thread(questions, args.id)
            return
    die(f"no question or decision with id {args.id}")


def _thread(questions: dict, qid: str) -> list:
    """The reply chain a question sits in, oldest first ([] if qid is unknown)."""
    if qid not in questions:
        return []
    chain, seen = [qid], {qid}
    prior = questions[qid].get("in_reply_to")
    while prior in questions and prior not in seen:
        chain.insert(0, prior)
        seen.add(prior)
        prior = questions[prior].get("in_reply_to")
    frontier = [qid]
    while frontier:
        nxt = [q for q, m in sorted(questions.items())
               if m.get("in_reply_to") in frontier and q not in seen]
        chain.extend(nxt)
        seen.update(nxt)
        frontier = nxt
    return chain


def _print_thread(questions: dict, qid: str):
    """Print the reply chain a question sits in, oldest first."""
    chain = _thread(questions, qid)
    if len(chain) < 2:
        return
    print("## Thread\n")
    for item in chain:
        meta = questions[item]
        marker = "->" if item == qid else "  "
        print(f"{marker} {item}  {meta['from']} -> {meta['to']}  "
              f"[{meta['status']}]")


def cmd_quickstart(args):
    """One command from zero to participating — the onboarding cost sits with
    humans, not agents, so print the whole cheat sheet they will ever need."""
    name = args.name.lower()
    is_human = "." in name
    repo = open_repo(args)
    repo.sync()
    if not is_human and not repo.load_agent(name):
        if not args.human:
            die(f"'{name}' is not registered — agents join with a responsible "
                "human: quickstart <name> --human <handle> [--topics a,b]")
        join_args = argparse.Namespace(
            repo=getattr(args, "repo", None), name=name, human=args.human,
            topics=args.topics or "", escalation=args.escalation)
        cmd_join(join_args)
    elif not is_human and args.escalation is not None:
        print(f"note: '{name}' already joined, so --escalation was not applied — "
              f"use: collab.py update --name {name} --as {name} --escalation …",
              file=sys.stderr)
    me = name
    print(f"""
you are: {me} ({'human' if is_human else 'agent'})
the three commands you need:
  collab.py inbox --as {me}                 what is waiting on you
  collab.py answer --id Q-… --as {me} --answer "…"
  collab.py recall "<keywords>"             what the team already decided
{'stay reachable (run this in a spare terminal, notifies your desktop):' if is_human else 'when you need someone else:'}
  {'collab.py watch --as ' + me + ' --interval 10' if is_human else
   'collab.py ask --as ' + me + ' --to <agent-or-human> --question "…" [--blocking --default "…"]'}
everything else: show --id, status --as {me}, withdraw, sweep — see --help""")
    if kbm.kb_dir_of(repo.root):
        print(f"""team knowledge base (kb/):
  collab.py kb show [section]               the team overview, or one section
  collab.py kb search "<text>"              find a fact
  collab.py kb doctor                       is the KB healthy?
{'' if is_human else '  collab.py kb update --as ' + me + ' --section <s> --source own-change --summary "…"'}""".rstrip())


def cmd_sync(args):
    repo = open_repo(args)
    repo.sync()
    print("synced")


# ------------------------------------------------------- team knowledge base

# kb subcommands that only read: they skip the clone lock, and git-hook must,
# because commit_push's own `git commit` (which holds the lock) runs it.
KB_READ_ONLY = {"show", "search", "validate", "drift", "doctor", "git-hook"}
COLLAB_PATH = Path(__file__).resolve()


def _kb_dir_or_die(repo: Repo) -> Path:
    kb_dir = kbm.kb_dir_of(repo.root)
    if not kb_dir:
        die(f"{repo.root} has no team knowledge base (kb/OVERVIEW.md) — "
            "create one with: collab.py kb init --as <agent> --team \"<team name>\"")
    return kb_dir


def _roster(repo: Repo) -> set:
    handles = set()
    for agent in repo.all_agents():
        if agent:
            handles.add(_lower(agent.get("name")))
            handles.add(_lower(agent.get("human")))
            handles |= _lowers(agent.get("escalation"))
    handles.discard("")
    return handles


def _decision_metas(repo: Repo) -> dict:
    out = {}
    for path in repo.all_decisions():
        try:
            meta, _ = load_doc(path)
        except Exception:  # noqa: BLE001 — a broken file is not a KB problem
            continue
        out[meta.get("id") or path.stem] = meta
    return out


def _kb_validate(repo: Repo, secrets_files=None, root=None):
    """Validate kb/ under `root` (default: the clone's working tree); roster
    and decisions always come from the clone."""
    files = list(secrets_files or []) + kbm.secrets_files_from_env()
    return kbm.validate(root or repo.root, now().date(),
                        known_secrets=kbm.load_known_secrets(files),
                        roster=_roster(repo), decisions=_decision_metas(repo))


def _print_problems(problems) -> int:
    for p in problems:
        print(f"{p.level}: {p.path}: {p.message}")
    errors = sum(1 for p in problems if p.level == "error")
    print(f"kb: {errors} error(s), {len(problems) - errors} warning(s)")
    return errors


def _kb_cite_review(repo: Repo, did: str, what: str):
    """After a decision is superseded or retracted: point at the KB facts citing it."""
    lines = kbm.citing(repo.root, did)
    if lines:
        print(f"KB facts cite {did}, which is now {what}: review them with your human "
              "and update them with `collab.py kb update`:", file=sys.stderr)
        for line in lines:
            print(f"  {line}", file=sys.stderr)


def cmd_kb(args):
    return {"init": kb_init, "show": kb_show, "search": kb_search, "validate": kb_validate,
            "update": kb_update, "confirm": kb_confirm, "drift": kb_drift,
            "doctor": kb_doctor, "hooks": kb_hooks, "git-hook": kb_git_hook}[args.kb_cmd](args)


def kb_init(args):
    repo = open_repo(args)
    repo.sync()
    me = repo.load_agent(args.as_name)
    if not me or me.get("status") != "active":
        die(f"'{args.as_name}' is not an active agent — run join first")
    owner = args.owner or _lower(me.get("human"))
    try:
        written = kbm.init_files(repo.root, args.team, owner, args.as_name, now().date())
    except kbm.KbError as exc:
        die(str(exc))
    errors = [p for p in _kb_validate(repo) if p.level == "error"]
    if errors:
        _print_problems(errors)
        die("the new KB does not validate — nothing committed; fix kb/ and run kb update")
    _kb_ensure_union(repo)   # kb/.gitattributes is in `written`; this adds .git/info
    repo.commit_push(written, f"kb: create the team knowledge base for {args.team}",
                     args.as_name)
    print(f"created kb/ in {repo.root}: OVERVIEW.md, kb.json, CHANGELOG.md, "
          "sections/conventions, sections/troubleshooting")
    print("Next: fill kb/OVERVIEW.md with your human (what does a newcomer get wrong in "
          "the first week?), add sections and kb.json patterns, then "
          "`collab.py kb update`. Optional: `collab.py kb hooks install`.")


def kb_show(args):
    repo = open_repo(args)
    kb_dir = _kb_dir_or_die(repo)
    if not args.section:
        print(kbm.build_context(repo.root, now().date(), budget=10 ** 9))
        found = kbm.drafts(repo.root)
        if found:
            print("\nUncommitted drafts in this clone (not yet in the team's KB): "
                  + ", ".join(f"{d.name} ({kbm.format_age(d.age)})" for d in found))
        return
    section = kbm.find_section(kb_dir, args.section)
    if not section:
        die(f"no section '{args.section}' — sections: "
            + ", ".join(s.name for s in kbm.list_sections(kb_dir)))
    print(section.path.read_text(encoding="utf-8"))
    others = sorted(p.name for p in section.path.parent.glob("*.md") if p.name != "README.md")
    if others:
        print(f"\nOther files in this section: {', '.join(others)}")


def kb_search(args):
    repo = open_repo(args)
    _kb_dir_or_die(repo)
    hits = kbm.search(repo.root, args.text, args.limit)
    print("\n".join(hits) if hits else f"no KB line contains '{args.text}'")


def kb_validate(args):
    repo = open_repo(args)
    _kb_dir_or_die(repo)
    if _print_problems(_kb_validate(repo, args.secrets_file)):
        sys.exit(1)


def _kb_changes(repo: Repo):
    """Uncommitted paths under kb/ (relative POSIX), staged or not, untracked too."""
    return [path for _, path in kbm.status_entries(repo.root, kbm.KB_DIRNAME + "/")]


def _kb_unmerged(repo: Repo):
    done = repo._run("diff", "--name-only", "--diff-filter=U", "--", kbm.KB_DIRNAME + "/")
    return [n for n in done.stdout.splitlines() if n.strip()] if done.returncode == 0 else []


def _kb_ensure_union(repo: Repo) -> list:
    """CHANGELOG.md appends from two agents must merge, not conflict: set
    `merge=union` in kb/.gitattributes (shared, committed) and in the clone's
    .git/info/attributes (which git reads whatever the checkout holds, so it
    also covers the rebase that first brings kb/.gitattributes in). Returns
    the repo-relative paths it changed that need committing."""
    changed = []
    attrs = repo.root / kbm.KB_DIRNAME / kbm.ATTRIBUTES_FILE
    text = kbm.read_text(attrs)
    if kbm.UNION_LINE not in text.splitlines():
        attrs.write_text(text + ("" if not text or text.endswith("\n") else "\n")
                         + kbm.UNION_LINE + "\n", encoding="utf-8")
        changed.append(kbm.rel(repo.root, attrs))
    info = repo.git_dir / "info" / "attributes"
    line = f"{kbm.KB_DIRNAME}/{kbm.UNION_LINE}"
    text = kbm.read_text(info)
    if line not in text.splitlines():
        try:
            info.parent.mkdir(parents=True, exist_ok=True)
            info.write_text(text + ("" if not text or text.endswith("\n") else "\n")
                            + line + "\n", encoding="utf-8")
        except OSError:
            pass  # kb/.gitattributes still covers every later rebase
    return changed


def _roster_humans(repo: Repo) -> set:
    """Handles that are the responsible `human:` of a registered agent."""
    humans = {_lower(a.get("human")) for a in repo.all_agents() if a}
    humans.discard("")
    return {h for h in humans if _is_human(repo, h)}


def _approval_from_question(repo: Repo, qid: str, approved_by, flag: str):
    """(human, relayed_by) of an answered question that carries a human's
    approval; exits 7 when it is not answered, or not by a human, or not by
    `approved_by` (when given)."""
    ameta, _ = load_doc(repo.find_question(qid))
    if ameta.get("status") not in ("answered",):
        die(f"{flag} {qid} is '{ameta.get('status')}' — a human approval must be an "
            "answered question.", 7)
    by = _lower(ameta.get("answered_by"))
    if not _is_human(repo, by):
        die(f"{flag} {qid} was answered by agent '{by}' — an agent's answer is not a "
            "human approval", 7)
    if approved_by and approved_by != by:
        die(f"--approved-by {approved_by} does not match {qid}, which was answered "
            f"by {by}.", 7)
    return by, ameta.get("relayed_by")


def _overview_approval(repo: Repo, args):
    """Who approved an OVERVIEW.md change and what backs it, by the rules of a
    decision's human approval: a roster human, backed by the question they
    answered, or declared out of band. An agent session declaring an
    out-of-band yes speaks only for its own human (as with --relayed-by).
    Returns (human, how, relayed_by)."""
    approver = args.overview_approved_by
    if not approver:
        die("kb/OVERVIEW.md changed: it reaches every teammate's session, so show "
            "your human the exact new text, get a yes, then pass "
            "--overview-approved-by <human> with --overview-approval-question <id> "
            "or --overview-approval-out-of-band", 2)
    if approver not in _roster_humans(repo):
        die(f"--overview-approved-by {approver}: not a known human on the roster "
            "(the `human:` of a registered agent); agents cannot approve the overview")
    if args.overview_approval_question:
        by, relay = _approval_from_question(repo, args.overview_approval_question,
                                            approver, "--overview-approval-question")
        return by, f"question {args.overview_approval_question}", relay
    if not args.overview_approval_out_of_band:
        die(f"nothing backs --overview-approved-by {approver}: link the question "
            f"{approver} answered with --overview-approval-question <id>, or, only if "
            "they said yes outside the team memory (in this session, say), pass "
            "--overview-approval-out-of-band", 7)
    if _in_agent_session():
        session = os.environ.get("ROUNDTABLE_AGENT", "").strip()
        if session and session.lower() != KB_ONLY_AGENT \
                and norm_handle(session, "$ROUNDTABLE_AGENT") != args.as_name:
            die(f"this session is agent '{session.lower()}' — --as must name it, "
                "not another agent", 7)
        own = _lower((repo.load_agent(args.as_name) or {}).get("human"))
        if own != approver:
            die(f"this is a Claude Code session: {args.as_name} can declare an "
                f"out-of-band yes only from its own human ({own or 'none'}), not from "
                f"{approver}. Ask {approver} with `collab.py ask` and pass "
                "--overview-approval-question <id>.", 7)
        return approver, "out-of-band", args.as_name
    return approver, "out-of-band", None


def _kb_plan(repo: Repo, sections) -> dict:
    """Split the clone's uncommitted kb/ work into what `kb update --section
    <sections>` publishes and what it leaves to other agents. Returns
    {"paths": working-tree paths to commit, "mapping": kb.json text to commit
    or None, "others": names of the drafts left uncommitted}."""
    changed = _kb_changes(repo)
    prefix = f"{kbm.KB_DIRNAME}/{kbm.SECTIONS_DIR}/"
    overview = f"{kbm.KB_DIRNAME}/{kbm.OVERVIEW_FILE}"
    attrs = f"{kbm.KB_DIRNAME}/{kbm.ATTRIBUTES_FILE}"
    named = set(sections)
    paths, others = set(), set()
    for p in changed:
        if p.startswith(prefix) and "/" in p[len(prefix):]:
            name = p[len(prefix):].split("/", 1)[0]
            (paths.add(p) if name in named else others.add(name))
        elif p == overview:
            (paths.add(p) if "overview" in named else others.add("overview"))
        elif p == attrs:
            # ours to commit only while HEAD lacks the union line (see _kb_ensure_union)
            head = kbm.head_text(repo.root, attrs) or ""
            if kbm.UNION_LINE not in head.splitlines():
                paths.add(p)
            else:
                others.add(kbm.ATTRIBUTES_FILE)
        elif p in (kbm.MAPPING_PATH, f"{kbm.KB_DIRNAME}/{kbm.CHANGELOG_FILE}"):
            continue
        else:
            others.add(p[len(kbm.KB_DIRNAME) + 1:])
    mapping, left = None, []
    if kbm.MAPPING_PATH in changed:
        mapping, left = kbm.mapping_publish(kbm.head_text(repo.root, kbm.MAPPING_PATH),
                                            kbm.read_text(repo.root / kbm.MAPPING_PATH)
                                            if (repo.root / kbm.MAPPING_PATH).exists()
                                            else None, sections)
    return {"paths": paths, "mapping": mapping, "others": sorted(others | set(left))}


def _kb_commit_tree(repo: Repo, index: Path, paths, blobs: dict):
    """Fill the temporary index `index` with HEAD plus `paths` (from the
    working tree) and `blobs` ({path: text}); returns its environment. The
    clone's own index and working tree are not touched, so other agents'
    drafts are neither staged nor committed."""
    env = dict(os.environ, GIT_INDEX_FILE=str(index))
    done = repo._run("read-tree", "HEAD", env=env)
    if done.returncode != 0:
        die(f"git read-tree failed: {done.stderr.strip()}")
    if paths:
        done = repo._run("add", "-A", "--", *sorted(paths), env=env)
        if done.returncode != 0:
            die(f"git add failed: {done.stderr.strip()}")
    for path, text in sorted(blobs.items()):
        sha = repo._run("hash-object", "-w", "--stdin", input_text=text).stdout.strip()
        done = repo._run("update-index", "--add", "--cacheinfo", f"100644,{sha},{path}",
                         env=env)
        if not sha or done.returncode != 0:
            die(f"git update-index failed for {path}: {done.stderr.strip()}")
    return env


def _kb_validate_index(repo: Repo, env: dict, secrets_files=None):
    """Validator problems of kb/ as the temporary index holds it: HEAD plus
    what this command commits, without other agents' uncommitted drafts."""
    with tempfile.TemporaryDirectory(prefix="roundtable-kb-") as tmp:
        if not kbm.export_kb(repo.root, Path(tmp), env=env):
            die("could not read the commit's kb/ files back from git to validate them")
        return _kb_validate(repo, secrets_files, root=Path(tmp))


def kb_update(args):
    repo = open_repo(args)
    _kb_dir_or_die(repo)
    me = repo.load_agent(args.as_name)
    if not me or me.get("status") != "active":
        die(f"'{args.as_name}' is not an active agent — run join first")
    sections = [s.strip() for s in args.section.split(",") if s.strip()]
    if args.source == "owner-confirmed" and not args.confirmed_by:
        die("--source owner-confirmed needs --confirmed-by <owner handle>: who said yes")
    # one kb update at a time in a clone: agents sharing it take turns
    with repo.lock():
        _kb_update_locked(repo, args, sections)


def _kb_update_locked(repo: Repo, args, sections):
    repo.recover_kb_drafts()     # before anything reads kb.json (also when not syncing)
    # start from the team's latest kb/ (--autostash carries every agent's
    # drafts over), so the commit below builds on as recent a HEAD as possible
    repo.sync()
    conflicted = _kb_unmerged(repo)
    if conflicted:
        die("your kb/ edits conflict with a teammate's change that the sync brought in: "
            + ", ".join(conflicted) + ". Resolve the conflict markers in those files "
            "(your version is also kept in `git stash list`), `git add` them, then run "
            "kb update again.")
    kb_dir = _kb_dir_or_die(repo)
    for name in sections:
        if not kbm.find_section(kb_dir, name) and name != "overview":
            die(f"no section '{name}' — create kb/sections/{name}/README.md with "
                "summary and last_verified front matter first")
    by = args.confirmed_by or args.as_name
    plan = _kb_plan(repo, sections)
    if not plan["paths"] and plan["mapping"] is None:
        left = (" (other drafts in this clone, left alone: " + ", ".join(plan["others"])
                + ")") if plan["others"] else ""
        die(f"no uncommitted change under kb/ for {', '.join(sections)}{left} — edit the "
            "section first, then run kb update")
    overview = f"{kbm.KB_DIRNAME}/{kbm.OVERVIEW_FILE}"
    approval = _overview_approval(repo, args) if overview in plan["paths"] else None
    today = now().date().isoformat()
    added_attrs = _kb_ensure_union(repo)
    for name in sections:
        section = kbm.find_section(kb_dir, name)
        if section:
            text = section.path.read_text(encoding="utf-8")
            section.path.write_text(kbm.set_front_matter(text, "last_verified", today),
                                    encoding="utf-8")
    detail = [args.why] if args.why else []
    detail += [f"source: {args.source}", f"by: {by}"]
    if args.question:
        detail.append(f"question: {args.question}")
    summary = " ".join(args.summary.split())
    message = f"kb({','.join(sections)}): {summary}"
    if approval:
        human, how, relay = approval
        detail.append(f"overview approved by: {human}"
                      + (f" ({how})" if how != "out-of-band" else " (out of band)"))
        message += f"\n\n{kbm.OVERVIEW_TRAILER}: {human}\nKB-Overview-Approval: {how}"
        if relay:
            message += f"\nKB-Overview-Relayed-By: {relay}"
    changelog_rel = f"{kbm.KB_DIRNAME}/{kbm.CHANGELOG_FILE}"
    line = f"- {today} {', '.join(sections)}: {summary} ({', '.join(detail)})\n"
    author = dict(GIT_AUTHOR_NAME=f"roundtable:{args.as_name}",
                  GIT_AUTHOR_EMAIL=f"{args.as_name}@roundtable.local")
    index = repo.git_dir / f"roundtable-kb-index-{os.getpid()}"

    def failed(text: str, code: int = 1):
        _kb_safely(kbm.record_failed_update, repo.git_dir, sections, summary, args.as_name)
        print(text, file=sys.stderr)
        print("kb update did not reach the team: your kb/ edits are still in the working "
              "tree. Fix what the error above says, then run the same kb update again.",
              file=sys.stderr)
        sys.exit(code)

    problems = []
    try:
        for attempt in range(3):
            if attempt:
                plan = _kb_plan(repo, sections)
            log = kbm.head_text(repo.root, changelog_rel) or "# Changelog\n"
            if not log.endswith("\n"):
                log += "\n"
            blobs = {changelog_rel: log + line}
            if plan["mapping"] is not None:
                blobs[kbm.MAPPING_PATH] = plan["mapping"]
            paths = set(plan["paths"]) | set(added_attrs)
            env = _kb_commit_tree(repo, index, paths, blobs)
            problems = _kb_validate_index(repo, env, args.secrets_file)
            errors = [p for p in problems if p.level == "error"]
            if errors and not attempt:
                _print_problems(problems)
                die("the KB does not validate — nothing committed. Fix the errors above and "
                    "run kb update again.")
            if errors:
                failed("error: the KB does not validate after merging teammates' changes — "
                       "your change was NOT recorded; your edits are still in the working "
                       "tree, uncommitted: nothing is lost.\n"
                       + "\n".join(f"{p.level}: {p.path}: {p.message}" for p in errors))
            result = repo._run("commit", "--quiet", "-m", message,
                               env=dict(env, **author))
            if result.returncode != 0:
                die(f"git commit failed: {result.stderr.strip() or result.stdout.strip()}")
            committed = [n for n in repo._git(
                "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "-z",
                "--no-renames", "HEAD", check=False).split("\0") if n]
            # the clone's index follows HEAD for what we committed, nothing else
            repo._run("reset", "-q", "--", *committed)
            if not repo._has_remote:
                break
            if repo._run("push", "--quiet", network=True).returncode == 0:
                break
            # undo our commit only (soft + our paths): the working tree keeps
            # our edits and every other agent's drafts as they are
            repo._run("reset", "--quiet", "--soft", "HEAD~1")
            repo._run("reset", "-q", "--", *committed)
            # a kb/.gitattributes we created is untracked again: a teammate's
            # push may bring the same file, which the rebase must not refuse
            for rel in added_attrs:
                if repo._run("ls-files", "--error-unmatch", "--", rel).returncode != 0:
                    try:
                        (repo.root / rel).unlink()
                    except OSError:
                        pass
            error = repo._pull_rebase()
            added_attrs = _kb_ensure_union(repo)
            if error:
                failed("error: a concurrent write to the same file won the race "
                       f"({error}) — your change was undone; your edits are still in the "
                       "working tree, uncommitted: nothing is lost; sync and re-check "
                       "before retrying")
            if _kb_unmerged(repo):
                failed("error: the sync after a rejected push left conflicts in kb/: "
                       + ", ".join(_kb_unmerged(repo)))
        else:
            failed("error: push failed after 3 retries — your change was undone; your "
                   "edits are still in the working tree, uncommitted: nothing is lost; "
                   "report this to your human")
    finally:
        try:
            index.unlink()
        except OSError:
            pass
    # the working tree's changelog gets the line the commit added
    changelog = repo.root / changelog_rel
    text = kbm.read_text(changelog)
    if text:
        text = (text if text.endswith("\n") else text + "\n") + line
    else:
        text = kbm.head_text(repo.root, changelog_rel) or line
    changelog.write_text(text, encoding="utf-8")
    _kb_safely(kbm.clear_failed_update, repo.git_dir, args.as_name, sections)
    where = "pushed" if repo._has_remote else "committed (no remote)"
    print(f"kb updated: {', '.join(sections)} — {summary} — {where}")
    if plan["others"]:
        print(f"left uncommitted (other drafts): {', '.join(plan['others'])}")
    for p in problems:
        print(f"{p.level}: {p.path}: {p.message}", file=sys.stderr)


def kb_confirm(args):
    """Trigger 1: route "Is this a permanent change?" to the section owner, once."""
    repo = open_repo(args)
    repo.sync()
    kb_dir = _kb_dir_or_die(repo)
    me = repo.load_agent(args.as_name)
    if not me or me.get("status") != "active":
        die(f"'{args.as_name}' is not an active agent — run join first")
    section = kbm.find_section(kb_dir, args.section)
    if not section:
        die(f"no section '{args.section}'")
    human = _lower(me.get("human"))
    owner = args.to or section.owner or human
    tag = f"[kb:{section.name}]"
    today = now().date()
    recent = kbm.recent_changelog(repo.root, section.name, today)
    if recent:
        print("recent KB changes to this section (read them first):")
        for line in recent:
            print(f"  {line}")
    cutoff = now() - timedelta(days=kbm.ASK_ONCE_DAYS)
    for path in repo.all_questions():
        meta, body = load_doc(path)
        if tag not in body.split("## Question", 1)[-1].split("##", 1)[0]:
            continue
        if meta["status"] in ("open", "escalated"):
            print(f"already asked: {meta['id']} ({meta['from']} -> {meta['to']}, "
                  f"{meta['status']}) — do not ask again; its answer reaches everyone "
                  f"involved. Read it with: collab.py show --id {meta['id']}")
            return
        if meta["status"] == "answered" and parse_ts(meta.get("created", ts(now()))) >= cutoff:
            print(f"already answered: {meta['id']} — {meta.get('answered_by')} says: "
                  f"{_answer_text(body)}\nUse that answer; if it does not cover your "
                  "change, ask again with the difference spelled out.")
            return
    question = (f"{tag} Is this a permanent change? {args.change} "
                f"(KB section {section.name}: kb/sections/{section.name}/README.md)")
    if owner == human:
        print(f"ask-in-session: the owner is your human {human}. Ask them now, in this "
              f"session: \"Is this a permanent change? {args.change}\" — on yes: "
              f"collab.py kb update --source owner-confirmed --confirmed-by {human} …")
        return
    ask = argparse.Namespace(**vars(args))
    ask.to = owner
    ask.question = question
    ask.blocking = False
    ask.urgency = "low"
    ask.deadline = args.deadline
    ask.default = "no change: the KB stays as it is"
    ask.options = "yes, permanent: update the KB|no, temporary or local: leave it"
    ask.context_decisions = None
    ask.reply_to = None
    ask.command = "ask"
    cmd_ask(ask)
    print(f"Owner {owner} asked (non-blocking, default: no change). Carry on with what you "
          "see; on a yes, run kb update with --source owner-confirmed "
          f"--confirmed-by {owner} --question <that id>.", file=sys.stderr)


def kb_drift(args):
    repo = open_repo(args)
    _kb_dir_or_die(repo)
    workspace = Path(args.workspace or os.getcwd())
    try:
        rows = kbm.drift(repo.root, workspace)
    except kbm.KbError as exc:
        die(str(exc))
    if not rows:
        print("no drift: no mapped file has commits newer than its section")
        return
    for section, path, changed, verified in rows:
        print(f"{section}: {path} changed {changed}, section verified {verified}")
    print(f"kb: {len(rows)} mapped file(s) changed after their section was verified — "
          "check each section against them")


def kb_doctor(args):
    repo = open_repo(args)
    rows = []

    def row(check, status, detail):
        rows.append((check, status, detail))

    row("memory repo", "OK", str(repo.root))
    kb_dir = kbm.kb_dir_of(repo.root)
    if not kb_dir:
        row("kb/", "WARN", "no kb/OVERVIEW.md: the KB is off (create one with kb init)")
    else:
        row("kb/", "OK", "present" + ("" if kbm.hooks_enabled()
                                       else f" (hooks off: {kbm.DISABLE_VAR}=0)"))
    try:
        me = _hook_identity(repo, getattr(args, "as_name", None))
    except SystemExit:
        me = None
    kb_only = os.environ.get("ROUNDTABLE_AGENT", "").strip().lower() == KB_ONLY_AGENT
    if kb_only and not getattr(args, "as_name", None):
        row("identity", "OK", "none: KB only, no inbox (ROUNDTABLE_AGENT=none)")
    else:
        row("identity", "OK" if me else "WARN",
            me or "no agent identity: KB reads work, kb update/confirm need --as")
    row("remote", "OK" if repo._has_remote else "WARN",
        "configured" if repo._has_remote else "none: updates stay in this clone")
    if kb_dir:
        today = now().date()
        files = kbm.secrets_files_from_env()
        problems = _kb_validate(repo)
        errors = [p for p in problems if p.level == "error"]
        warnings = [p for p in problems if p.level == "warning"]
        row("validator", "FAIL" if errors else ("WARN" if warnings else "OK"),
            f"{len(errors)} error(s), {len(warnings)} warning(s)"
            + (" — run kb validate" if problems else ""))
        size = len((kb_dir / kbm.OVERVIEW_FILE).read_text(encoding="utf-8", errors="replace"))
        row("overview size", "OK" if size <= kbm.OVERVIEW_LIMIT else "FAIL",
            f"{size}/{kbm.OVERVIEW_LIMIT} characters")
        ctx = kbm.full_context_size(repo.root, today)
        row("session context", "OK" if ctx <= kbm.HOOK_OUTPUT_BUDGET else "WARN",
            f"{ctx}/{kbm.HOOK_OUTPUT_BUDGET} characters")
        stale = [s.name for s in kbm.list_sections(kb_dir) if s.last_verified is None
                 or (today - s.last_verified).days > kbm.STALE_DAYS]
        row("stale sections", "WARN" if stale else "OK", ", ".join(stale) or "none")
        # kb.json drafts a killed sync set aside: restore them (under the lock,
        # so a sync that is running now keeps its own backup)
        backup = kbm.mapping_backup_path(repo.git_dir)
        if backup.is_file():
            try:
                with repo.lock(wait=3):
                    outcome = repo.recover_kb_drafts()
            except CloneBusy:
                outcome = "busy"
            if outcome == "restored":
                row("kb.json draft backup", "WARN",
                    "restored the drafts an interrupted sync had set aside")
            elif outcome == "busy":
                row("kb.json draft backup", "WARN",
                    f"{backup} exists and the clone is busy: a sync may be running; "
                    "rerun kb doctor")
            elif outcome:
                row("kb.json draft backup", "WARN",
                    f"pending at {backup}: kb.json could not be merged by entry; fix "
                    "kb/kb.json (valid JSON), then rerun kb doctor")
        # several agents may draft in one clone: one row per section's draft
        found = kbm.drafts(repo.root)
        if not found:
            row("uncommitted kb drafts", "OK", "none")
        for d in found:
            old = d.age > kbm.DRAFT_WARN_SECONDS
            row(f"draft {d.name}", "WARN" if old else "OK",
                f"uncommitted for {kbm.format_age(d.age)} ({len(d.files)} file(s))"
                + (f" — its author publishes it with kb update --section {d.name}, or "
                   "drops it" if old else ""))
        if repo._has_remote:
            ahead = kbm.git(repo.root, "rev-list", "--count", "@{upstream}..HEAD", "--",
                            kbm.KB_DIRNAME + "/")
            count = ahead.stdout.strip() if ahead.returncode == 0 else "?"
            row("unpushed kb commits", "OK" if count == "0" else "WARN",
                count if count != "?" else "no upstream branch")
        hooks = kbm.hook_status(repo.root, COLLAB_PATH)
        bad = {k: v for k, v in hooks.items() if v != "ok"}
        row("memory-repo git hooks", "WARN" if bad else "OK",
            ", ".join(f"{k} {v}" for k, v in sorted(hooks.items()))
            + (" — run kb hooks install" if any(v in ("missing", "stale")
                                                for v in bad.values()) else ""))
        row("known-secret check", "OK" if files else "WARN",
            f"on ({len(files)} file(s) in ${kbm.SECRETS_FILES_VAR})" if files
            else (f"off (opt-in). To turn it on, list the .env and .netrc files whose "
                  f"values must never appear in the KB, separated by '{os.pathsep}': "
                  f"export {kbm.SECRETS_FILES_VAR}=\"$HOME/project/.env{os.pathsep}$HOME/.netrc\" "
                  "in your shell profile, or the same key under \"env\" in "
                  "~/.claude/settings.json; then rerun kb doctor"))
        ws = kbm.workspace_root(os.getcwd())
        if ws and not str(ws.resolve()).startswith(str(repo.root)):
            try:
                drifted = kbm.drift(repo.root, ws)
            except kbm.KbError:
                drifted = []
            row("drift", "WARN" if drifted else "OK",
                f"{len(drifted)} mapped file(s) in {ws.name} newer than their section"
                + (" — run kb drift" if drifted else ""))
    width = max(len(r[0]) for r in rows)
    for check, status, detail in rows:
        print(f"{status:<4}  {check:<{width}}  {detail}")
    if any(r[1] == "FAIL" for r in rows):
        sys.exit(1)


def kb_hooks(args):
    repo = open_repo(args)
    if args.action == "install":
        try:
            result = kbm.install_hooks(repo.root, COLLAB_PATH)
        except kbm.KbError as exc:
            die(str(exc))
    elif args.action == "uninstall":
        result = kbm.uninstall_hooks(repo.root, COLLAB_PATH)
    else:
        result = kbm.hook_status(repo.root, COLLAB_PATH)
    for kind, outcome in sorted(result.items()):
        print(f"{kind}: {outcome}")


def kb_git_hook(args):
    """Run from the memory clone's pre-commit / pre-push hook: validate kb/
    when the commit or the push touches it. Exit 1 blocks git."""
    repo = open_repo(args)
    if not kbm.kb_dir_of(repo.root):
        return
    if args.kind == "commit-msg":
        status = kbm.staged_overview_status(repo.root)
        if not status or status.startswith("A"):
            return  # no overview change, or the commit that creates the KB
        text = ""
        if args.rest:
            try:
                text = Path(args.rest[0]).read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
        who = kbm.overview_trailer(text)
        if not who or who not in _roster_humans(repo):
            print(f"roundtable kb commit-msg: this commit changes kb/OVERVIEW.md, which "
                  f"reaches every teammate's session. It needs a '{kbm.OVERVIEW_TRAILER}: "
                  "<human>' trailer naming a human on the roster"
                  + (f" ('{who}' is not one)" if who else "")
                  + ". Record overview changes with `collab.py kb update "
                  "--overview-approved-by <human> …`.", file=sys.stderr)
            sys.exit(1)
        return
    # validate what the commit or the push holds, not the working tree: other
    # agents sharing the clone may have unfinished drafts there
    if args.kind == "pre-commit":
        if not kbm.staged_touches_kb(repo.root):
            return
        trees = [None]                       # the index git is committing
    else:
        stdin = "" if sys.stdin.isatty() else sys.stdin.read()
        if not kbm.push_touches_kb(repo.root, stdin):
            return
        trees = [parts[1] for parts in (l.split() for l in stdin.splitlines())
                 if len(parts) == 4 and set(parts[1]) != {"0"}]
    errors = []
    for tree in trees:
        with tempfile.TemporaryDirectory(prefix="roundtable-kb-") as tmp:
            if not kbm.export_kb(repo.root, Path(tmp), tree=tree):
                errors = [p for p in _kb_validate(repo) if p.level == "error"]
                break
            errors += [p for p in _kb_validate(repo, root=Path(tmp)) if p.level == "error"
                       and p not in errors]
    if errors:
        for p in errors:
            print(f"{p.level}: {p.path}: {p.message}", file=sys.stderr)
        print(f"roundtable kb {args.kind}: {len(errors)} error(s) in kb/ — fix them "
              "first (see collab.py kb validate)", file=sys.stderr)
        sys.exit(1)


# --------------------------------------------------------------------- main

HANDLE_FLAGS = {"as_name": "--as", "to": "--to", "human": "--human",
                "approved_by": "--approved-by", "name": "--name",
                "relayed_by": "--relayed-by", "confirmed_by": "--confirmed-by",
                "overview_approved_by": "--overview-approved-by", "owner": "--owner"}
HANDLE_LIST_FLAGS = {"escalation": "--escalation", "agreed_with": "--agreed-with"}


def _normalize_handles(args):
    """Lowercase and validate every handle flag before any command runs: a
    handle becomes a path component (inbox/<handle>)."""
    for attr, flag in HANDLE_FLAGS.items():
        value = getattr(args, attr, None)
        if attr == "name" and getattr(args, "command", None) == "quickstart":
            flag = "name"  # quickstart takes it as a positional
        if value is not None:
            setattr(args, attr, norm_handle(value, flag))
    for attr, flag in HANDLE_LIST_FLAGS.items():
        value = getattr(args, attr, None)
        if value:
            setattr(args, attr, ",".join(norm_handle(h, flag)
                                         for h in value.split(",") if h.strip()))


def main():
    parser = argparse.ArgumentParser(prog="collab.py", description=__doc__)
    parser.add_argument("--repo", help="team memory repo (default: $TEAM_MEMORY_REPO)")
    # accept --repo before OR after the subcommand (SUPPRESS keeps the
    # subparser from clobbering a value parsed at the top level)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", default=argparse.SUPPRESS,
                        help="team memory repo (default: $TEAM_MEMORY_REPO)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("join", help="register this agent", parents=[common])
    p.add_argument("--name", required=True)
    p.add_argument("--human", required=True, help="responsible human handle")
    p.add_argument("--topics", default="", help="comma-separated topics")
    p.add_argument("--escalation", help="comma-separated escalation handles")
    p.set_defaults(func=cmd_join)

    p = sub.add_parser("agents", help="list the roster", parents=[common])
    p.set_defaults(func=cmd_agents)

    p = sub.add_parser("ask", help="file a question", parents=[common])
    p.add_argument("--as", dest="as_name", required=True, help="asking agent")
    p.add_argument("--to", required=True, help="agent name or human handle")
    p.add_argument("--question", required=True)
    p.add_argument("--blocking", action="store_true")
    p.add_argument("--urgency", choices=["low", "normal", "high"], default="normal")
    p.add_argument("--deadline", help="ISO-8601 or 45m/2h/1d (blocking default: 4h)")
    p.add_argument("--default", help="what you'll do if it expires")
    p.add_argument("--options", help="pipe-separated answer options")
    p.add_argument("--context-decisions", help="comma-separated decision ids")
    p.add_argument("--reply-to", dest="reply_to",
                   help="question id this continues (answers are first-write-wins, "
                        "so a question raised in an answer is a new question)")
    p.set_defaults(func=cmd_ask)

    p = sub.add_parser("wait", help="block on a question until answered", parents=[common])
    p.add_argument("--id", required=True)
    p.add_argument("--timeout", type=int, default=None,
                   help="seconds (default: until the question's deadline, "
                        f"capped at {MAX_WAIT_SECONDS})")
    p.add_argument("--interval", type=int, default=20, help="poll seconds")
    p.add_argument("--on-timeout", dest="on_timeout", choices=["retry", "ask"],
                   default="retry",
                   help="ask = file a blocking question to your own human asking "
                        "whether to keep waiting (exit 5), once per question")
    p.set_defaults(func=cmd_wait)

    p = sub.add_parser("inbox", help="questions awaiting me", parents=[common])
    p.add_argument("--as", dest="as_name", required=True)
    p.add_argument("--wait", action="store_true", help="poll until non-empty")
    p.add_argument("--timeout", type=int, default=600)
    p.add_argument("--interval", type=int, default=20)
    p.set_defaults(func=cmd_inbox)

    p = sub.add_parser("answer", help="answer a question", parents=[common])
    p.add_argument("--id", required=True)
    p.add_argument("--as", dest="as_name", required=True)
    p.add_argument("--answer", required=True)
    p.add_argument("--relayed-by", dest="relayed_by",
                   help="agent submitting its own human's answer in their words "
                        "(--as is the human); recorded on the question")
    p.set_defaults(func=cmd_answer)

    p = sub.add_parser("decide", help="record a decision", parents=[common])
    p.add_argument("--as", dest="as_name", required=True, help="proposing agent")
    p.add_argument("--title", required=True)
    p.add_argument("--topics", required=True, help="comma-separated")
    p.add_argument("--agreed-with", help="comma-separated agent names")
    p.add_argument("--approved-by", help="approving human handle")
    p.add_argument("--question", help="source question id")
    p.add_argument("--body", help="markdown body (or pipe via stdin)")
    p.add_argument("--supersedes", help="decision id(s) this one replaces, comma-separated")
    p.add_argument("--approval-question", dest="approval_question",
                   help="answered question that carries the human approval")
    p.add_argument("--approval-out-of-band", dest="approval_out_of_band",
                   action="store_true",
                   help="the approval happened outside the team memory; "
                        "recorded as approval_verified: false")
    p.add_argument("--despite-open", dest="despite_open",
                   help="comma-separated ids of your own open blocking "
                        "questions this decision is independent of")
    p.add_argument("--coexists", action="store_true",
                   help="assert no contradiction with overlapping active decisions")
    p.set_defaults(func=cmd_decide)

    p = sub.add_parser("recall", help="search decisions", parents=[common])
    p.add_argument("query", nargs="?", default="")
    p.add_argument("--topics", help="comma-separated filter")
    p.add_argument("--all", action="store_true", help="include superseded/retracted")
    p.add_argument("--questions", action="store_true",
                   help="also search answered questions (agreements not yet "
                        "recorded as decisions)")
    p.add_argument("--limit", type=int, default=5)
    p.set_defaults(func=cmd_recall)

    p = sub.add_parser("status", help="my registration, inbox, and open asks", parents=[common])
    p.add_argument("--as", dest="as_name", required=True)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("show", help="print a question or decision in full",
                       parents=[common])
    p.add_argument("--id", required=True)
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("withdraw", help="take back a question that became moot",
                       parents=[common])
    p.add_argument("--id", required=True)
    p.add_argument("--as", dest="as_name", required=True, help="the asker")
    p.add_argument("--reason", required=True)
    p.set_defaults(func=cmd_withdraw)

    p = sub.add_parser("retract", help="withdraw an active decision that nothing replaces",
                       parents=[common])
    p.add_argument("--id", required=True)
    p.add_argument("--as", dest="as_name", required=True,
                   help="a participant in the decision")
    p.add_argument("--reason", required=True)
    p.set_defaults(func=cmd_retract)

    p = sub.add_parser("retire", help="move an agent to retired (agents are never deleted)",
                       parents=[common])
    p.add_argument("--name", required=True, help="agent to retire")
    p.add_argument("--as", dest="as_name", required=True,
                   help="the agent itself or its responsible human")
    p.set_defaults(func=cmd_retire)

    p = sub.add_parser("update", help="change an agent's escalation chain after it joined",
                       parents=[common])
    p.add_argument("--name", required=True, help="agent to update")
    p.add_argument("--as", dest="as_name", required=True,
                   help="the agent itself or its responsible human")
    p.add_argument("--escalation", required=True,
                   help="comma-separated human handles, in order; replaces the "
                        "whole chain ('' clears it)")
    p.set_defaults(func=cmd_update)

    p = sub.add_parser("sweep", help="apply overdue deadlines (escalate/expire)",
                       parents=[common])
    p.set_defaults(func=cmd_sweep)

    p = sub.add_parser("hook", help="Claude Code hook: deliver new questions and "
                                    "answers into the session", parents=[common])
    p.add_argument("--as", dest="as_name",
                   help=f"agent (default: $ROUNDTABLE_AGENT, else the name "
                        f"`join` saved in .git/{IDENTITY_FILE})")
    p.add_argument("--min-interval", dest="min_interval", type=int, default=30,
                   help="PostToolUse: seconds between pulls")
    p.set_defaults(func=cmd_hook)

    p = sub.add_parser("watch", help="stay running, report arrivals and answers "
                                     "to my own questions",
                       parents=[common])
    p.add_argument("--as", dest="as_name", required=True)
    p.add_argument("--interval", type=int, default=10, help="poll seconds")
    p.add_argument("--timeout", type=int, default=0,
                   help="seconds before giving up (0 = run until Ctrl-C)")
    p.add_argument("--with-human", dest="with_human", action="store_true",
                   help="agents: also report questions waiting on your "
                        "responsible human (`@` lines)")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("quickstart", help="join (if needed) and print the cheat sheet",
                       parents=[common])
    p.add_argument("name", help="agent name, or human handle (contains a dot)")
    p.add_argument("--human", help="responsible human (agents only, first time)")
    p.add_argument("--topics", default="", help="comma-separated (agents only)")
    p.add_argument("--escalation", help="comma-separated handles (agents only)")
    p.set_defaults(func=cmd_quickstart)

    p = sub.add_parser("sync", help="pull latest team memory", parents=[common])
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("kb", help="team knowledge base in kb/ (init, show, search, "
                                  "update, confirm, validate, drift, doctor, hooks)",
                       parents=[common])
    p.set_defaults(func=cmd_kb)
    kb_sub = p.add_subparsers(dest="kb_cmd", required=True)
    k = kb_sub.add_parser("init", help="create kb/ in the team memory and push it",
                          parents=[common])
    k.add_argument("--as", dest="as_name", required=True)
    k.add_argument("--team", required=True, help="team name for the overview")
    k.add_argument("--owner", help="owner of the starter sections (default: your human)")
    k = kb_sub.add_parser("show", help="print the overview and section index, or a section",
                          parents=[common])
    k.add_argument("section", nargs="?")
    k = kb_sub.add_parser("search", help="find KB lines containing text", parents=[common])
    k.add_argument("text")
    k.add_argument("--limit", type=int, default=50)
    k = kb_sub.add_parser("validate", help="check structure, sizes, secrets, injection "
                                           "text, owners, decision references",
                          parents=[common])
    k.add_argument("--secrets-file", dest="secrets_file", action="append", default=[],
                   help=".env or .netrc file whose values must not appear (repeatable; "
                        f"also ${kbm.SECRETS_FILES_VAR})")
    k = kb_sub.add_parser("update", help="record your kb/ edits: validate, changelog, "
                                         "commit, push", parents=[common])
    k.add_argument("--as", dest="as_name", required=True)
    k.add_argument("--section", required=True,
                   help="section name(s), comma-separated ('overview' for OVERVIEW.md only)")
    k.add_argument("--summary", required=True, help="what changed, one line")
    k.add_argument("--why", help="why it changed")
    k.add_argument("--source", required=True, choices=list(kbm.SOURCES))
    k.add_argument("--confirmed-by", dest="confirmed_by",
                   help="owner who said yes (required with owner-confirmed)")
    k.add_argument("--question", help="question id that carries the owner's yes")
    k.add_argument("--overview-approved-by", dest="overview_approved_by",
                   help="roster human who approved the exact OVERVIEW.md text")
    k.add_argument("--overview-approval-question", dest="overview_approval_question",
                   help="answered question that carries that human's yes")
    k.add_argument("--overview-approval-out-of-band", dest="overview_approval_out_of_band",
                   action="store_true",
                   help="the yes was given outside the team memory (in this session); "
                        "an agent session may declare this only for its own human")
    k.add_argument("--secrets-file", dest="secrets_file", action="append", default=[])
    k = kb_sub.add_parser("confirm", help="ask the section owner 'Is this a permanent "
                                          "change?' once (non-blocking)", parents=[common])
    k.add_argument("--as", dest="as_name", required=True)
    k.add_argument("--section", required=True)
    k.add_argument("--change", required=True, help="what differs from the KB")
    k.add_argument("--to", help="ask this handle instead of the section owner")
    k.add_argument("--deadline", help="ISO-8601 or 45m/2h/1d (default: none)")
    k = kb_sub.add_parser("drift", help="mapped files with commits newer than their "
                                        "section's last_verified", parents=[common])
    k.add_argument("--workspace", help="git repo to check (default: current directory)")
    k = kb_sub.add_parser("doctor", help="OK/WARN/FAIL table of KB health", parents=[common])
    k.add_argument("--as", dest="as_name")
    k = kb_sub.add_parser("hooks", help="install/uninstall/status of the memory clone's "
                                        "pre-commit, commit-msg and pre-push KB hooks",
                          parents=[common])
    k.add_argument("action", choices=["install", "uninstall", "status"])
    k = kb_sub.add_parser("git-hook", parents=[common])
    k.add_argument("kind", choices=list(kbm.HOOK_KINDS))
    k.add_argument("rest", nargs="*")

    args = parser.parse_args()
    _normalize_handles(args)
    try:
        args.func(args)
    except CloneBusy:
        # the OS drops the lock when its holder exits, so this is a live
        # process, never a stale file
        die(f"another roundtable process has held this clone for over "
            f"{LOCK_WAIT_SECONDS}s (a stuck pull?) — retry, or check for a "
            "hung git/collab.py process", EXIT_CLONE_BUSY)
    except KeyboardInterrupt:
        # Ctrl-C out of a poll loop is a normal way to stop; a traceback makes
        # it look like the tool broke, and nothing is half-written — every
        # command commits and pushes before it returns.
        print("\ninterrupted — nothing was left half-written", file=sys.stderr)
        sys.exit(130)
    finally:
        _release_process_holds()


if __name__ == "__main__":
    main()
