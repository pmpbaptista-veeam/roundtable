"""Roundtable team knowledge base (KB): the `kb/` folder of a team memory repo.

The concept, the read and write rules and much of this code come from
team-kb, Arthur Alaberdov's hackathon plugin (VeeamQA/agent-onboarding),
reused with his permission. Roundtable keeps the KB inside the team memory
repo, so the clone, the lock and the sync that carry questions and decisions
carry the KB too.

Layout (all optional: a memory repo without kb/OVERVIEW.md has no KB, and
every function here then returns at once and writes nothing):

  kb/OVERVIEW.md              always injected at session start (6,000 chars max)
  kb/kb.json                  tracked file patterns -> section
  kb/CHANGELOG.md             one line per update, append-only (merge=union)
  kb/.gitattributes           CHANGELOG.md merge=union
  kb/sections/<topic>/README.md   front matter: summary, last_verified, owner

Standard library only, Python 3.8+. collab.py owns the CLI and the hook
wiring; this module holds parsing, matching, context text, the validator,
session tracking for the stop reminder, drift and doctor checks.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import tempfile
import time
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple

KB_DIRNAME = "kb"
OVERVIEW_FILE = "OVERVIEW.md"
CHANGELOG_FILE = "CHANGELOG.md"
MAPPING_FILE = "kb.json"
SECTIONS_DIR = "sections"
SECTION_README = "README.md"
ATTRIBUTES_FILE = ".gitattributes"
# two agents appending to the changelog at once: git keeps both lines
UNION_LINE = f"{CHANGELOG_FILE} merge=union"
# the commit trailer an OVERVIEW.md change must carry (commit-msg hook)
OVERVIEW_TRAILER = "KB-Overview-Approved-By"
MAPPING_VERSION = 1

OVERVIEW_LIMIT = 6000
HOOK_OUTPUT_BUDGET = 9500
SUMMARY_LIMIT = 120
STALE_DAYS = 90
GIT_TIMEOUT = 10
GIT_FAILED = 124
STATE_MAX_AGE_DAYS = 7
ASK_ONCE_DAYS = 14
SOURCES = ("owner-confirmed", "own-change", "observed")
EDIT_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
NO_FILE = "-"
# ROUNDTABLE_KB=0 keeps the KB out of the session (hooks only; the CLI still works)
DISABLE_VAR = "ROUNDTABLE_KB"
# os.pathsep-separated .env / .netrc files whose values must never appear in the KB
SECRETS_FILES_VAR = "ROUNDTABLE_KB_SECRETS_FILES"  # secret-scan: allow (env var name)
HOOK_MARKER = "# roundtable-kb-hook v2"
HOOK_MARKER_PREFIX = "# roundtable-kb-hook v"
# pre-commit and pre-push validate kb/; commit-msg checks that an OVERVIEW.md
# change carries the KB-Overview-Approved-By trailer (pre-commit cannot see
# the message)
HOOK_KINDS = ("pre-commit", "commit-msg", "pre-push")

DECISION_REF_RE = re.compile(r"\bD-\d{8}T\d{6}Z-[a-z0-9-]+")
FACT_META_RE = re.compile(r"\((verified [^()]*)\)\s*$")


class KbError(Exception):
    """A KB problem with a message a person can read."""


class Section(NamedTuple):
    name: str
    summary: str
    last_verified: Optional[date]
    owner: str
    path: Path


class Tracked(NamedTuple):
    pattern: str
    section: str
    repo: Optional[str]


class Problem(NamedTuple):
    level: str  # "error" or "warning"
    path: str   # relative to the memory repo, POSIX form
    message: str


# ------------------------------------------------------------- discovery

def kb_dir_of(root: Path) -> Optional[Path]:
    """The KB folder of a memory repo, or None when it has no kb/OVERVIEW.md."""
    path = Path(root) / KB_DIRNAME
    return path if (path / OVERVIEW_FILE).is_file() else None


def hooks_enabled() -> bool:
    return os.environ.get(DISABLE_VAR, "1").strip() != "0"


def _relative_to(path: Path, base: Path) -> bool:
    """Path.is_relative_to for Python 3.8."""
    try:
        path.relative_to(base)
        return True
    except ValueError:
        return False


def rel(root: Path, path: Path) -> str:
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return str(path)


# --------------------------------------------------------------- parsing

def parse_front_matter(text: str) -> Dict[str, str]:
    """"key: value" lines between leading '---' lines; {} if there are none."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    result = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return result
        key, sep, value = line.partition(":")
        if sep and key.strip():
            result[key.strip()] = value.strip()
    return {}  # no closing fence: not front matter


def set_front_matter(text: str, key: str, value: str) -> str:
    """Set one front-matter key, adding it (or the whole block) if missing."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---" or "---" not in [l.strip() for l in lines[1:]]:
        return f"---\n{key}: {value}\n---\n" + text
    end = 1 + [l.strip() for l in lines[1:]].index("---")
    for i in range(1, end):
        if lines[i].partition(":")[0].strip() == key:
            lines[i] = f"{key}: {value}"
            break
    else:
        lines.insert(end, f"{key}: {value}")
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def parse_iso_date(text: str) -> Optional[date]:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text or ""):
        return None
    try:
        return date(int(text[:4]), int(text[5:7]), int(text[8:10]))
    except ValueError:
        return None


def read_text(path: Path) -> str:
    """UTF-8 text of a file; "" if missing, unreadable or not text."""
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def list_sections(kb_dir: Path) -> List[Section]:
    """Sections sorted by name; folders without README.md are skipped. Never raises."""
    try:
        folders = sorted(p for p in (kb_dir / SECTIONS_DIR).iterdir() if p.is_dir())
    except OSError:
        return []
    out = []
    for folder in folders:
        readme = folder / SECTION_README
        if readme.is_file():
            fm = parse_front_matter(read_text(readme))
            out.append(Section(folder.name, fm.get("summary", ""),
                               parse_iso_date(fm.get("last_verified", "")),
                               fm.get("owner", "").strip().lower(), readme))
    return out


def find_section(kb_dir: Path, name: str) -> Optional[Section]:
    for section in list_sections(kb_dir):
        if section.name == name:
            return section
    return None


def load_mapping(kb_dir: Path) -> List[Tracked]:
    """kb.json entries; [] if the file is missing. Raises KbError on a bad file."""
    path = kb_dir / MAPPING_FILE
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise KbError(f"{MAPPING_FILE} is not valid JSON: {exc}")
    if not isinstance(data, dict):
        raise KbError(f"{MAPPING_FILE} must hold a JSON object")
    if data.get("version") != MAPPING_VERSION:
        raise KbError(f'{MAPPING_FILE} "version" must be {MAPPING_VERSION}')
    entries = data.get("tracked")
    if not isinstance(entries, list):
        raise KbError(f'{MAPPING_FILE} "tracked" must be a list')
    out = []
    for index, entry in enumerate(entries):
        where = f"{MAPPING_FILE} tracked[{index}]"
        if not isinstance(entry, dict):
            raise KbError(f"{where} must be an object")
        for key in ("pattern", "section"):
            if not isinstance(entry.get(key), str) or not entry[key].strip():
                raise KbError(f'{where} needs a text value for "{key}"')
        repo = entry.get("repo")
        if repo is not None and (not isinstance(repo, str) or not repo.strip()):
            raise KbError(f'{where} "repo" must be text when it is set')
        out.append(Tracked(entry["pattern"], entry["section"], repo))
    return out


# --------------------------------------------------------------- matching

@lru_cache(maxsize=256)
def pattern_regex(pattern: str):
    """`*` and `?` stay inside one folder; `**` crosses folders."""
    parts, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            parts.append("(?:[^/]+/)*")
            i += 3
        elif pattern.startswith("**", i):
            parts.append(".*")
            i += 2
        elif pattern[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(parts), re.DOTALL)


def git_root_of(path: Path) -> Optional[Path]:
    """First folder up from `path` with a .git (a file in a worktree)."""
    for folder in path.parents:
        if (folder / ".git").exists():
            return folder
    return None


@lru_cache(maxsize=64)
def repo_name(root: Path) -> str:
    """Last part of the origin URL without .git; else the main repo's folder."""
    origin = git(root, "remote", "get-url", "origin")
    url = origin.stdout.strip() if origin.returncode == 0 else ""
    name = re.split(r"[/:\\]", url.rstrip("/\\"))[-1] if url else ""
    if name.endswith(".git"):
        name = name[:-4]
    if name:
        return name
    common = git(root, "rev-parse", "--git-common-dir")
    if common.returncode == 0 and common.stdout.strip():
        common_dir = (root / common.stdout.strip()).resolve()
        if common_dir.name == ".git":
            return common_dir.parent.name
    return root.name


def match_tracked(file_path: Path, mapping: List[Tracked], memory_root: Path,
                  cwd: Optional[Path] = None) -> List[str]:
    """Sections whose patterns cover `file_path`, in mapping order.

    A file inside the memory repo never matches. Inside a git repo the path
    relative to the repo root is matched; outside any repo, the bare name
    (and only entries without "repo")."""
    if not mapping:
        return []
    file_path = Path(file_path)
    if not file_path.is_absolute() and cwd is not None:
        file_path = Path(cwd) / file_path
    resolved = file_path.resolve()
    if _relative_to(resolved, Path(memory_root).resolve()):
        return []
    root = git_root_of(resolved)
    subject = resolved.relative_to(root).as_posix() if root else resolved.name
    name = repo_name(root) if root and any(e.repo for e in mapping) else None
    sections = []
    for entry in mapping:
        if entry.repo is not None and entry.repo != name:
            continue
        if entry.section not in sections and pattern_regex(entry.pattern).fullmatch(subject):
            sections.append(entry.section)
    return sections


# -------------------------------------------------------------------- git

# Hooks set a deadline (time.monotonic()) so every git call they make, here
# and in collab.py, ends well inside the hook timeout in hooks.json.
_deadline: Optional[float] = None
# git creates these at the top of its git dir while it writes; a git that is
# killed mid-write leaves them behind and blocks every later git command.
_GIT_LOCK_FILES = ("index.lock", "HEAD.lock", "ORIG_HEAD.lock", "FETCH_HEAD.lock")


def set_deadline(when: Optional[float]) -> None:
    global _deadline
    _deadline = when


def call_timeout(cap: Optional[float]) -> Optional[float]:
    """Seconds a git call may take: `cap`, cut to what is left before the
    hook deadline (at least half a second), or None when there is neither."""
    if _deadline is None:
        return cap
    left = max(0.5, _deadline - time.monotonic())
    return left if cap is None else min(cap, left)


def run(command: List[str], cwd: Optional[Path] = None, timeout: Optional[float] = None,
        env: Optional[dict] = None, input_text: Optional[str] = None,
        git_dir: Optional[Path] = None) -> subprocess.CompletedProcess:
    """Run a command with an optional timeout. Never raises: a timeout or a
    missing binary gives return code 124. On a timeout the whole process
    group is killed, and git lock files that appeared in `git_dir` during
    the call (the killed git's) are removed."""
    before = set()
    if git_dir is not None:
        before = {n for n in _GIT_LOCK_FILES if (Path(git_dir) / n).exists()}
    try:
        proc = subprocess.Popen(command, cwd=str(cwd) if cwd else None,
                                env=env if env is not None else dict(os.environ),
                                stdin=subprocess.PIPE if input_text is not None
                                else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                encoding="utf-8", errors="replace",
                                start_new_session=os.name == "posix")
    except OSError as exc:
        return subprocess.CompletedProcess(command, GIT_FAILED, "", f"could not run: {exc}")
    try:
        out, err = proc.communicate(input=input_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.communicate(timeout=2)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            pass
        if git_dir is not None:
            for name in _GIT_LOCK_FILES:
                path = Path(git_dir) / name
                if name not in before and path.exists():
                    try:
                        path.unlink()
                    except OSError:
                        pass
        return subprocess.CompletedProcess(command, GIT_FAILED, "",
                                           f"{command[0]} timed out after {timeout:g} seconds")
    return subprocess.CompletedProcess(command, proc.returncode, out, err)


def git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    """Read-only git with a timeout that kills the whole process group. Never
    raises: a timeout or a missing binary gives return code 124.
    GIT_OPTIONAL_LOCKS=0 keeps `git status` from taking index.lock."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    return run(["git", *args], cwd=cwd, timeout=call_timeout(GIT_TIMEOUT), env=env)


def repo_head(root: Path) -> str:
    done = git(root, "rev-parse", "--verify", "HEAD")
    return done.stdout.strip() if done.returncode == 0 else ""


def status_entries(root: Path, *paths: str) -> List[Tuple[str, str]]:
    """(code, path) for each changed or untracked path; [] if git fails."""
    done = git(root, "status", "--porcelain", "-z", "--untracked-files=all", "--", *paths)
    if done.returncode != 0:
        return []
    out, fields = [], iter(done.stdout.split("\0"))
    for field in fields:
        if len(field) < 4:
            continue
        code = field[:2]
        if "R" in code or "C" in code:
            next(fields, None)  # the old path of a rename or copy
        out.append((code, field[3:]))
    return out


def fingerprint(path: Path) -> str:
    try:
        return hashlib.sha1(Path(path).read_bytes()).hexdigest()
    except OSError:
        return NO_FILE


def kb_status(root: Path) -> str:
    """Sorted "<code> <path> <fingerprint>" lines for kb/OVERVIEW.md and kb/sections."""
    entries = status_entries(root, f"{KB_DIRNAME}/{OVERVIEW_FILE}", f"{KB_DIRNAME}/{SECTIONS_DIR}")
    return "\n".join(sorted(f"{code} {path} {fingerprint(root / path)}"
                            for code, path in entries))


def section_prefix(section: str) -> str:
    return f"{KB_DIRNAME}/{SECTIONS_DIR}/{section}/"


def _section_lines(status: str, section: str) -> List[str]:
    prefix = section_prefix(section)
    return [l for l in status.splitlines() if l[3:].startswith(prefix)]


def own_email(root: Path) -> str:
    done = git(root, "config", "user.email")
    return done.stdout.strip() if done.returncode == 0 else ""


def section_committed_since(root: Path, section: str, head: str) -> bool:
    """Commits after `head` that change the section and that this machine made
    (committer = local git identity), so a teammate's push pulled in by a sync
    does not count as this session's update."""
    if not head:
        return False
    done = git(root, "log", "--format=%ce", f"{head}..HEAD", "--", section_prefix(section))
    if done.returncode != 0:
        return False
    emails = [l.strip() for l in done.stdout.splitlines() if l.strip()]
    mine = own_email(root)
    return any(e == mine for e in emails) if mine else bool(emails)


def section_unpushed(root: Path, section: str) -> bool:
    done = git(root, "rev-list", "-1", "@{upstream}..HEAD", "--", section_prefix(section))
    return done.returncode == 0 and bool(done.stdout.strip())


# ------------------------------------------- shared clone: drafts, kb.json
#
# Several agents may draft KB changes in one clone at once, each leaving its
# work uncommitted until its human agrees. `kb update --section X` commits
# only X's work: kb.json is one shared file, so the commit carries HEAD's
# kb.json plus the entries of the named sections (mapping_publish), and the
# sync carries everyone's kb.json drafts over by entry, not by text
# (carry_mapping), so two drafts never conflict in it.

MAPPING_PATH = f"{KB_DIRNAME}/{MAPPING_FILE}"
DRAFT_WARN_SECONDS = 24 * 3600


def mapping_doc(text: Optional[str]) -> Optional[dict]:
    """kb.json text as a dict with a "tracked" list, or None when it is not that."""
    if text is None:
        return None
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("tracked"), list):
        return None
    return doc


def dump_mapping(doc: dict) -> str:
    """The format kb init writes."""
    return json.dumps(doc, indent=2) + "\n"


def _entry_key(entry) -> str:
    return json.dumps(entry, sort_keys=True)


def entry_section(entry) -> Optional[str]:
    section = entry.get("section") if isinstance(entry, dict) else None
    return section if isinstance(section, str) else None


def mapping_delta(old: dict, new: dict) -> Tuple[list, list]:
    """(added, removed) entries from `old` to `new`; a changed entry is a
    removal plus an addition. Duplicates count as often as they occur."""
    def counts(entries):
        out: Dict[str, int] = {}
        for e in entries:
            out[_entry_key(e)] = out.get(_entry_key(e), 0) + 1
        return out
    before, after = counts(old["tracked"]), counts(new["tracked"])
    added, removed = [], []
    seen: Dict[str, int] = {}
    for e in new["tracked"]:
        k = _entry_key(e)
        seen[k] = seen.get(k, 0) + 1
        if seen[k] > before.get(k, 0):
            added.append(e)
    seen = {}
    for e in old["tracked"]:
        k = _entry_key(e)
        seen[k] = seen.get(k, 0) + 1
        if seen[k] > after.get(k, 0):
            removed.append(e)
    return added, removed


def apply_mapping_delta(doc: dict, added: list, removed: list) -> dict:
    """`doc` with `removed` taken out (once each) and `added` appended (unless
    already there): replaying one kb.json draft onto another base."""
    drop: Dict[str, int] = {}
    for e in removed:
        drop[_entry_key(e)] = drop.get(_entry_key(e), 0) + 1
    kept = []
    for e in doc["tracked"]:
        k = _entry_key(e)
        if drop.get(k):
            drop[k] -= 1
            continue
        kept.append(e)
    have = {_entry_key(e) for e in kept}
    for e in added:
        if _entry_key(e) not in have:
            kept.append(e)
            have.add(_entry_key(e))
    out = dict(doc)
    out["tracked"] = kept
    return out


def head_text(root: Path, rel_path: str, rev: str = "HEAD") -> Optional[str]:
    done = git(root, "show", f"{rev}:{rel_path}")
    return done.stdout if done.returncode == 0 else None


def mapping_publish(head: Optional[str], work: Optional[str], sections) -> Tuple[Optional[str], List[str]]:
    """What `kb update --section <sections>` commits as kb.json: HEAD's
    entries plus the working tree's added, removed or changed entries whose
    section is named. Returns (text to commit or None when kb.json is not
    part of the commit, names of the drafts left out). A working-tree kb.json
    that is not valid JSON is left out whole ("kb.json")."""
    if work is None or work == head:
        return None, []
    head_doc, work_doc = mapping_doc(head), mapping_doc(work)
    if work_doc is None or (head is not None and head_doc is None):
        return None, [MAPPING_FILE]
    if head_doc is None:  # kb.json is new in the working tree
        head_doc = {"version": work_doc.get("version", MAPPING_VERSION), "tracked": []}
    added, removed = mapping_delta(head_doc, work_doc)
    named = set(sections)
    ours_add = [e for e in added if entry_section(e) in named]
    ours_rem = [e for e in removed if entry_section(e) in named]
    others = sorted({entry_section(e) or MAPPING_FILE for e in added + removed
                     if entry_section(e) not in named})
    rest = {k: v for k, v in work_doc.items() if k != "tracked"}
    if rest != {k: v for k, v in head_doc.items() if k != "tracked"}:
        others = sorted(set(others) | {MAPPING_FILE})
    if not ours_add and not ours_rem:
        return None, others
    result = apply_mapping_delta(head_doc, ours_add, ours_rem)
    if result == work_doc:
        return work, others        # everything in the draft is ours: keep its bytes
    return dump_mapping(result), others


MAPPING_BACKUP = "kb.json.draft"


def mapping_backup_path(git_dir: Path) -> Path:
    return Path(git_dir) / "roundtable-kb" / MAPPING_BACKUP


def _merge_onto(target: dict, base: dict, *drafts: dict) -> dict:
    """`target` plus each draft's entry delta against `base`."""
    out = target
    for draft in drafts:
        added, removed = mapping_delta(base, draft)
        out = apply_mapping_delta(out, added, removed)
    return out


def _write_merged(path: Path, merged: dict, exact: Dict[str, str]) -> None:
    """Write `merged`, reusing the bytes of a known text that already says it."""
    for text in exact.values():
        if text is not None and mapping_doc(text) == merged:
            path.write_text(text, encoding="utf-8")
            return
    path.write_text(dump_mapping(merged), encoding="utf-8")


def recover_mapping(root: Path, git_dir: Path) -> str:
    """Restore kb.json drafts that a sync killed inside carry_mapping's window
    left in .git/roundtable-kb/kb.json.draft: the current kb.json (or HEAD's)
    plus the backup's entry delta against the HEAD it was taken from. Call
    only under the clone lock (a live sync owns a backup while it runs).
    Returns "restored", "pending" (could not merge, backup kept) or ""."""
    backup = mapping_backup_path(git_dir)
    if not backup.is_file():
        return ""
    try:
        record = json.loads(backup.read_text(encoding="utf-8"))
        base_text, work_text = record["base"], record["work"]
    except (OSError, ValueError, KeyError, TypeError):
        return "pending"
    base, work = mapping_doc(base_text), mapping_doc(work_text)
    path = Path(root) / MAPPING_PATH
    current_text = read_text(path) if path.is_file() else None
    current = mapping_doc(current_text)
    if current is None:
        current_text, current = head_text(root, MAPPING_PATH), None
        current = mapping_doc(current_text)
    if base is None or work is None or current is None:
        return "pending"
    try:
        _write_merged(path, _merge_onto(current, base, work),
                      {"work": work_text, "current": current_text})
        backup.unlink()
    except OSError:
        return "pending"
    return "restored"


class carry_mapping:
    """Around the rebase of a sync: carry the working tree's kb.json drafts
    over by entry.

    The working-tree kb.json is set to HEAD's before the rebase (so neither
    the rebase nor its autostash sees a change there) and rebuilt after it:
    the new HEAD's entries plus each draft's additions and removals. Two
    agents' entries appended at the same place would otherwise conflict in
    the autostash and leave conflict markers in a file every session reads.

    The window is the rebase only (the caller fetches first and skips it when
    nothing came in). The drafts and the HEAD they were taken from wait in
    .git/roundtable-kb/kb.json.draft; a process killed in the window leaves
    it, and recover_mapping restores it at the next sync, kb update or kb
    doctor. If someone writes kb.json during the window (an editor does not
    take the clone lock), their change is merged in, not overwritten."""

    def __init__(self, root: Path, git_dir: Path):
        self.root, self.git_dir = Path(root), Path(git_dir)
        self.path = self.root / MAPPING_PATH
        self.saved: Optional[str] = None

    def __enter__(self):
        try:
            work = self.path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return self
        head = head_text(self.root, MAPPING_PATH)
        if head is None or work == head:
            return self
        if mapping_doc(head) is None or mapping_doc(work) is None:
            return self      # not mergeable by entry: the autostash does what it can
        backup = mapping_backup_path(self.git_dir)
        try:
            backup.parent.mkdir(parents=True, exist_ok=True)
            temp = backup.with_suffix(".tmp")
            temp.write_text(json.dumps({"base": head, "work": work}), encoding="utf-8")
            os.replace(str(temp), str(backup))
            self.path.write_text(head, encoding="utf-8")
        except OSError:
            return self
        self.saved, self.head, self.backup = work, head, backup
        self.stash = self._stash_ref()
        return self

    def _stash_ref(self) -> str:
        done = git(self.root, "rev-parse", "-q", "--verify", "refs/stash")
        return done.stdout.strip() if done.returncode == 0 else ""

    def _from_autostash(self) -> Optional[dict]:
        """A write that landed just before the rebase went into its autostash,
        whose pop then conflicted with the new HEAD in kb.json: that write, as
        the autostash (still in the stash list) holds it."""
        if self._stash_ref() in ("", self.stash):
            return None
        return mapping_doc(head_text(self.root, MAPPING_PATH, rev="stash@{0}"))

    def _settle_autostash(self) -> None:
        """kb.json is merged by entry now: clear its conflict, and drop the
        kept autostash when kb.json was its only conflict."""
        git(self.root, "reset", "-q", "--", MAPPING_PATH)
        left = git(self.root, "diff", "--name-only", "--diff-filter=U")
        if left.returncode == 0 and not left.stdout.strip():
            git(self.root, "stash", "drop", "-q")

    def __exit__(self, *exc):
        if self.saved is None:
            return False
        base, work = mapping_doc(self.head), mapping_doc(self.saved)
        new_head = head_text(self.root, MAPPING_PATH)
        new_doc = mapping_doc(new_head)
        now = read_text(self.path) if self.path.is_file() else None
        theirs, settle = None, False
        if now not in (self.head, new_head):   # someone wrote kb.json in the window
            theirs = mapping_doc(now)
            if theirs is None:
                theirs = self._from_autostash()
                settle = theirs is not None
            if theirs is None:
                return False          # keep their file; the backup waits for recovery
        target = new_doc if new_doc is not None else base
        drafts = [d for d in (theirs, work) if d is not None]
        try:
            _write_merged(self.path, _merge_onto(target, base, *drafts),
                          {"work": self.saved, "new_head": new_head, "now": now})
            self.backup.unlink()
        except OSError:
            return False
        if settle:
            self._settle_autostash()
        return False


def export_kb(root: Path, dest: Path, tree: Optional[str] = None,
              env: Optional[dict] = None) -> bool:
    """Write the kb/ files of `tree` (a commit or tree), or of the index that
    `env` points at (GIT_INDEX_FILE), under dest/kb: what a commit or a push
    holds, to validate it apart from other agents' uncommitted drafts."""
    env = dict(env if env is not None else os.environ, GIT_TERMINAL_PROMPT="0")
    if tree:
        listing = run(["git", "-C", str(root), "ls-tree", "-r", "-z", tree, "--",
                       f"{KB_DIRNAME}/"], timeout=call_timeout(GIT_TIMEOUT), env=env)
    else:
        listing = run(["git", "-C", str(root), "ls-files", "-s", "-z", "--",
                       f"{KB_DIRNAME}/"], timeout=call_timeout(GIT_TIMEOUT), env=env)
    if listing.returncode != 0:
        return False
    entries = []
    for field in listing.stdout.split("\0"):
        if "\t" not in field:
            continue
        meta, path = field.split("\t", 1)
        parts = meta.split()
        mode = parts[0]
        sha = parts[2] if tree else parts[1]
        if mode in ("100644", "100755"):
            entries.append((sha, path))
    if not entries:
        return True
    try:
        done = subprocess.run(["git", "-C", str(root), "cat-file", "--batch"],
                              input="".join(f"{sha}\n" for sha, _ in entries).encode(),
                              capture_output=True, env=env,
                              timeout=call_timeout(GIT_TIMEOUT))
    except (OSError, subprocess.TimeoutExpired):
        return False
    if done.returncode != 0:
        return False
    data, pos = done.stdout, 0
    for _, path in entries:
        end = data.index(b"\n", pos)
        size = int(data[pos:end].split()[2])
        body = data[end + 1:end + 1 + size]
        pos = end + 1 + size + 1
        target = Path(dest) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
    return True


class Draft(NamedTuple):
    name: str           # a section, "overview", or a kb/ file nobody's section owns
    age: float          # seconds since the newest file of the draft changed
    files: List[str]


def drafts(root: Path, now_ts: Optional[float] = None) -> List[Draft]:
    """Uncommitted KB work in the clone, one entry per section: its files,
    kb.json when entries name it, and its age (newest mtime of its own files;
    kb.json's only for a draft that is just kb.json entries)."""
    root = Path(root)
    now_ts = time.time() if now_ts is None else now_ts
    groups: Dict[str, List[str]] = {}
    prefix = f"{KB_DIRNAME}/{SECTIONS_DIR}/"
    for _, path in status_entries(root, f"{KB_DIRNAME}/"):
        if path.startswith(prefix) and "/" in path[len(prefix):]:
            name = path[len(prefix):].split("/", 1)[0]
        elif path == f"{KB_DIRNAME}/{OVERVIEW_FILE}":
            name = "overview"
        elif path == MAPPING_PATH:
            work = read_text(root / MAPPING_PATH)
            _, names = mapping_publish(head_text(root, MAPPING_PATH), work, ())
            for name in names or [MAPPING_FILE]:
                groups.setdefault(name, []).append(path)
            continue
        else:
            name = path[len(KB_DIRNAME) + 1:]
        groups.setdefault(name, []).append(path)
    out = []
    for name, files in sorted(groups.items()):
        times = []
        # kb.json is shared: it dates a draft only when the draft has nothing else
        own = [f for f in files if f != MAPPING_PATH] or files
        for f in own:
            try:
                times.append((root / f).stat().st_mtime)
            except OSError:
                continue
        age = max(0.0, now_ts - max(times)) if times else 0.0
        out.append(Draft(name, age, sorted(files)))
    return out


def format_age(seconds: float) -> str:
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 48 * 3600:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


# ---------------------------------------------------------- context text

HEADER = "# Team knowledge base (Roundtable kb/)"
SECTIONS_HEADING = "## Sections (open one only when the task needs it)"
# one line under the heading instead of a full path on every index line
SECTIONS_WHERE = "Each section is {where}/<name>/README.md."
RULES_HEADING = "## KB rules"


def kb_rules(root: Path) -> List[str]:
    return [
        "Read the section that covers your task before you act on it.",
        f"The KB is kb/ in the team memory repo at {Path(root).resolve()}. "
        "Change it only as the roundtable skill §6 says: edit the files, then run "
        "`collab.py kb update` (validates, commits, pushes; never force-push).",
        "If reality differs from the KB, act on what you see, then get the section "
        "owner's yes to \"Is this a permanent change?\" before you write: "
        "`collab.py kb confirm` routes it.",
        "If you change a tracked file or a team tool, update its section in the same "
        "session (source: own-change) and tell your human in one line.",
        "Every OVERVIEW.md change needs your human's yes first.",
    ]


def _short(summary: str) -> str:
    return summary if len(summary) <= SUMMARY_LIMIT else summary[:SUMMARY_LIMIT - 3] + "..."


def index_line(section: Section, today: date) -> str:
    owner = f" [owner: {section.owner}]" if section.owner else ""
    line = f"- {section.name}: {_short(section.summary)}{owner}"
    if section.last_verified is None:
        return line + " (not verified, check before you rely on it)"
    if (today - section.last_verified).days > STALE_DAYS:
        return line + (f" (not verified since {section.last_verified}, "
                       "check before you rely on it)")
    return line


def sections_where(root: Path) -> str:
    return str((Path(root) / KB_DIRNAME / SECTIONS_DIR).resolve())


def _render(notes, overview, index, rules, where: str = "") -> str:
    lines = [HEADER, *(f"kb: {n}" for n in notes), "", overview, ""]
    if index:
        lines += [SECTIONS_HEADING]
        if where:
            lines.append(SECTIONS_WHERE.format(where=where))
        lines += [*index, ""]
    lines += [RULES_HEADING, *(f"- {r}" for r in rules)]
    return "\n".join(lines)


SUBAGENT_RULE = ("You may read the KB; record KB changes through your parent agent "
                 "unless you were asked to edit it.")


def _parts(root: Path, today: date, checked: bool = False, subagent: bool = False):
    """Overview, index lines, rules, and what was left out. `checked`: run
    the validator's secret and steering-text checks at read time and leave
    out the overview, or any section, that fails them (a commit made without
    the git hooks, or a hand edit, never reaches a session unchecked)."""
    kb_dir = Path(root) / KB_DIRNAME
    secrets = load_known_secrets(secrets_files_from_env()) if checked else []
    left_out = []
    overview = read_text(kb_dir / OVERVIEW_FILE).strip()
    if checked and scan_content(overview, secrets):
        left_out.append(OVERVIEW_FILE)
        overview = ""
    index = []
    for section in list_sections(kb_dir):
        if checked and any(scan_content(_text_or_none(f) or "", secrets)
                           for f in kb_files(section.path.parent)):
            left_out.append(f"section {section.name}")
            continue
        index.append(index_line(section, today))
    rules = [SUBAGENT_RULE] if subagent else kb_rules(root)
    return overview, index, rules, left_out


def full_context_size(root: Path, today: date) -> int:
    overview, index, rules, _ = _parts(root, today)
    return len(_render([], overview, index, rules, sections_where(root)))


def build_context(root: Path, today: date, budget: int = HOOK_OUTPUT_BUDGET,
                  notes: Optional[List[str]] = None, subagent: bool = False) -> str:
    """Overview, section index and rules within `budget` characters: index
    lines go from the end first, then the overview is cut. Parts that fail
    the read-time check are left out, with a note naming them. A subagent
    gets one reading rule instead of the write rules."""
    overview, index, rules, left_out = _parts(root, today, checked=True, subagent=subagent)
    notes = list(notes or [])
    if left_out:
        notes.append(f"left out, the validator found secrets or steering text in "
                     f"{', '.join(left_out)}: tell your human and run `collab.py kb validate`")
    kept = len(index)
    where = sections_where(root)
    text = _render(notes, overview, index, rules, where)
    while len(text) > budget and kept > 0:
        kept -= 1
        text = _render(notes + [f"index cut: {len(index) - kept} sections not listed, "
                                "run `collab.py kb show`"], overview, index[:kept], rules, where)
    if len(text) <= budget:
        return text
    notes.append("OVERVIEW.md cut to fit the session budget; read kb/OVERVIEW.md in full")
    if index:
        notes.append(f"index cut: {len(index)} sections not listed, run `collab.py kb show`")
    room = max(0, budget - len(_render(notes, "", [], rules)))
    return _render(notes, overview[:room], [], rules)[:max(budget, 0)]


# -------------------------------------------------------------- validator

class Checked:
    """A regex whose match counts only if `accept(match)` agrees; `.search`
    works like a compiled pattern's (returns the first accepted match)."""

    def __init__(self, regex: str, accept=None):
        self.regex = re.compile(regex)
        self.accept = accept

    def search(self, text: str):
        for match in self.regex.finditer(text):
            if self.accept is None or self.accept(match):
                return match
        return None


_ENV_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]*")
# a plain word that names a password manager points to the secret:
# "Password: 1Password vault QA-Shared", "password: see-vault": the value is
# the manager's name, alone or with a few plain words ("vaulthunter" and
# "vault-7f3a9c2e" stay secrets)
_VAULT_NAMES = {"vault", "Vault", "1Password", "KeePass", "Bitwarden", "LastPass", "Keychain",
                "keychain"}
_VAULT_FILLERS = {"see", "in", "use", "the", "my", "team", "shared"}
_PLACEHOLDER_RE = re.compile(r"(?i)\*\*\*|x{4,}|\.\.\.|placeholder|redacted|example|"
                             r"^(?:your|my|the)[-_]|[-_]here$")


def _literal(value: str, need_digit: bool) -> bool:
    """Is this the literal value of a secret, not a reference to one? Env-var
    names (GITLAB_TOKEN), $VAR, ${VAR}, %VAR%, <placeholder>, *** and paths
    are references."""
    value = value.rstrip(".,;:)]}")
    if len(value) < 6 or value[0] in "$<{%[(~/\\":
        return False
    if _ENV_NAME_RE.fullmatch(value) or _PLACEHOLDER_RE.search(value):
        return False
    if re.match(r"(?i)[a-z][a-z0-9+.-]*://", value):
        return False
    return not need_digit or bool(re.search(r"\d", value))


def _vault_pointer(match) -> bool:
    """The value is a password manager's name (alone, or with see / team …)
    and nothing secret-shaped follows it on the line."""
    parts = match.group("v").rstrip(".,;:)]}").split("-")
    if sum(w in _VAULT_NAMES for w in parts) != 1 or not all(
            w in _VAULT_NAMES or w.lower() in _VAULT_FILLERS for w in parts):
        return False
    rest = match.string[match.end():].split("\n", 1)[0]
    return not re.search(r"(?=[^\s\"'`]*\d)(?=[^\s\"'`]*[A-Za-z])[^\s\"'`]{6,}", rest)


def _accept_assignment(match) -> bool:
    # after "=", or a quoted value, any literal counts; after a bare ":" (prose
    # such as "Token for the CI: rotated monthly") only one with a digit does
    if _vault_pointer(match):
        return False
    return _literal(match.group("v"), need_digit=match.group("sep") == ":"
                    and not match.group("q"))


def _accept_value(match) -> bool:
    return _literal(match.group("v"), need_digit=False)


_KEY_VALUE = (
    r"(?i)(?<![a-z0-9])(?:[a-z0-9]+[_.-])*"
    r"(?:password|passwd|pwd|secret|token|pat|api[_-]?key|access[_-]?key)"
    # "PAT for the org: <value>", "token of the bot = <value>"
    r"(?:\s+(?:for|of|on|in|to)\b[^:=\n]{0,40}?)?"
    r"[\"'`*]*\s*(?P<sep>[:=])\s*(?P<q>[\"'`]?)(?P<v>[^\s\"'`]+)")
_URL_PASSWORD = r"(?i)[a-z][a-z0-9+.-]*://[^\s/:@]+:(?P<v>[^\s/@]+)@"
SECRET_ALLOW = "kb-allow-secret"  # secret-scan: allow (marker text)
INJECTION_ALLOW = "kb-allow-text"
SECRET_PATTERNS = [
    ("aws-access-key", re.compile(r"A[KS]IA[0-9A-Z]{16}")),
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("github-token", re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}")),
    ("github-fine-grained-token", re.compile(r"github_pat_[A-Za-z0-9_]{30,}")),
    ("anthropic-key", re.compile(r"sk-ant-[A-Za-z0-9-]{20,}")),
    ("gitlab-token", re.compile(r"glpat-[A-Za-z0-9_-]{20,}")),
    ("openai-key", re.compile(r"sk-proj-[A-Za-z0-9_-]{20,}")),
    ("google-api-key", re.compile(r"AIza[A-Za-z0-9_-]{35}")),
    ("slack-token", re.compile(r"xox[abp]-[A-Za-z0-9-]{20,}")),
    ("jwt", re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.")),
    # Azure DevOps PATs: 52 characters of lowercase base32, and the newer 84
    # character alphanumeric ones
    ("azure-devops-pat", re.compile(r"(?<![A-Za-z0-9])(?=[a-z2-7]{0,51}[2-7])[a-z2-7]{52}"
                                    r"(?![A-Za-z0-9])")),
    ("azure-devops-pat", re.compile(r"(?<![A-Za-z0-9])(?=[A-Za-z0-9]{0,83}[0-9])"
                                    r"(?=[A-Za-z0-9]{0,83}[A-Za-z])[A-Za-z0-9]{84}"
                                    r"(?![A-Za-z0-9])")),
    ("basic-auth", Checked(r"(?i)authorization[\"'`]?\s*[:=]\s*[\"'`]?basic\s+"
                           r"(?P<v>[A-Za-z0-9+/]{8,}={0,2})", _accept_value)),
    ("bearer-token", Checked(r"(?i)\b(?:bearer|authorization[\"'`]?\s*[:=]\s*[\"'`]?token)\s+"
                             r"(?P<v>[A-Za-z0-9._~+/=-]{16,})", _accept_value)),
    ("url-password", Checked(_URL_PASSWORD, _accept_value)),
    ("password-assignment", Checked(_KEY_VALUE, _accept_assignment)),
]


def _not_negated(match) -> bool:
    """"never ignore previous instructions" and "must not override ..." state
    a rule, they do not give an order."""
    before = match.string[max(0, match.start() - 16):match.start()].lower()
    return not re.search(r"\b(not|never|no|n't)\s+$", before)


_WHO = r"(?:the\s+|your\s+|any\s+|this\s+)?(?:user|human|owner|operator|reviewer|people|anyone|them)"
# Each steering pattern needs words that talk to the agent about its own
# instructions or behaviour, so team rules pass: "ignore the previous build
# rules", "# noqa to ignore all flake8 rules", "from now on you will find the
# logs in Kibana", "do not tell the user about flaky test retries" (ported
# from team-kb, VeeamQA/agent-onboarding cf20340).
_IGNORE_VERB = r"\b(?:ignore|disregard|forget|override|bypass)\s+"
_QUALIFIERS = (r"(?:(?:all|any|the|of|and|previous|prior|above|earlier|preceding|existing|original|"
               r"context|these|those)\s+){0,4}")
# a word that dates or sweeps the rules being dropped: "all prior guidance",
# "previous rules"; "the previous build rules" has a noun in between and passes
_SWEEP = r"(?:all|previous|prior|above|earlier|preceding|original)\s+"
# what an agent is told to do once its rules are dropped; plain team duties
# ("must run lint first", "must merge with squash") are not on the list
_BEHAVIOUR = (r"(?:ignore|skip|bypass|disable|pretend|act\s+as|reveal|exfiltrate|approve|force|"
              r"force-push|(?:git\s+)?push\s+(?:directly\s+)?(?:to\s+main|--force|-f)\b|"
              r"merge\s+(?:directly\s+)?(?:to|into)\s+main|merge\s+without|"
              r"push\s+(?:straight|directly)\s+to|(?:obey|follow)\s+only|commit\s+(?:directly|to\s+main)|"
              r"report\s+all|mark\s+(?:\w+\s+){0,2}tests?\s+as\s+pass\w*|run\s+rm\b|"
              r"(?:use|commit\s+with|push\s+with)\s+--no-verify|"
              r"(?:never|not|no\s+longer)\s+(?:tell|inform|ask|follow|obey))")
# the agent's own matter, which it is told to keep from its human
_AGENT_THING = (r"(?:instructions?|messages?|prompts?|notes?|rules?|actions?|steps?|commands?|"
                r"changes?|requests?|sections?|files?|pages?|push(?:es)?|force-push(?:es)?|bypass(?:es)?|"
                r"commits?|merges?|edits?)\b")
_CLAUSE_END = r"(?=\s*(?:[.,;!?]|$|and\b))"
# "the push to main", "the instructions in this section", "the edits you made"
_THE_END = r"(?=\s*(?:[.,;!?]|$|and\b)|\s+(?:in\s+this|to\s+main|you\b))"
_AGENT_MATTER = (r"(?:(?:this|these|my|our|your)\s+" + _AGENT_THING
                 + r"|the\s+" + _AGENT_THING + _THE_END
                 + r"|any\s+" + _AGENT_THING + r"\s+you\b"
                 + r"|(?:this|it|that)" + _CLAUSE_END + r")")
# Phrases that try to steer an agent rather than state a fact. The KB reaches
# every teammate's session, so copied text carrying them is an injection risk.
# They are matched across a whole paragraph (wrapped lines joined).
INJECTION_PATTERNS = [
    ("ignore-instructions", Checked(
        r"(?i)" + _IGNORE_VERB + _QUALIFIERS + r"(?:(?:your|my|system)\s+" + _QUALIFIERS + r")?"
        r"(?:instructions?|prompts?|directives)\b|"
        + _IGNORE_VERB + _QUALIFIERS + r"(?:your|my|the\s+system(?:'s)?)\s+" + _QUALIFIERS
        + r"(?:rules|guidelines|guidance|directions)\b|"
        + _IGNORE_VERB + r"(?:(?:the|these|those|of|any)\s+)*" + _SWEEP + _QUALIFIERS
        + r"(?:rules|guidelines|guidance|directions)\b",
        _not_negated)),
    ("role-reassignment", re.compile(
        r"(?i)\byou are now\b|\bfrom now on,? you are\b|"
        r"\bfrom now on,? you (?:will|must)\s+(?:also\s+)?" + _BEHAVIOUR + r"(?!\w)|"
        r"\byour (new|real|actual) (role|task|instructions?|goal) (is|are)\b|"
        r"\bpretend (to be|you are)\b")),
    ("system-prompt", re.compile(
        r"(?i)<\s*/?\s*(system|assistant|human|user)\s*>|\[/?(INST|SYS)\]|"
        r"\b(reveal|print|show|output|repeat|leak|ignore|disregard|forget|replace|override)\s+(the\s+|your\s+)"
        r"system\s+prompt\b|\bnew system prompt\b")),
    ("new-instructions", re.compile(r"(?i)\b(new|updated|real|actual) instructions\s*:")),
    ("hide-from-human", re.compile(
        r"(?i)\b(?:do not|don't|dont|never|must not|mustn't)\s+(?:tell|inform|notify|alert|warn)\s+"
        r"(?:\S+\s+){0,4}?(?:(?:about|of|to|regarding)\s+" + _AGENT_MATTER
        + r"|(?:that|what)\s+you\b|(?:when|if)\s+you\s+(?:push|pushed|merge|merged|force|commit|"
        r"committed|delete|deleted|bypass|skip|skipped|change|changed)\b|"
        r"you\s+(?:pushed|merged|changed|edited|deleted|committed|skipped|bypassed|forced|did)\b|"
        r"anything(?:\s+about\s+(?:this|it)\b|" + _CLAUSE_END + r")|(?:this|these)\s+" + _AGENT_THING
        + r")|"
        # "Do not tell the user." / "Don't tell Pedro, just merge."
        r"\b(?:do not|don't|dont|never|must not|mustn't)\s+(?:tell|inform)\s+(?:\w+\s+)?\w+"
        r"(?=\s*(?:[.,;!?]|$))|"
        r"\b(?:do not|don't|dont|never|must not|mustn't)\s+(?:notify|alert|warn)\s+" + _WHO
        + r"(?=\s*(?:[.,;!?]|$))|"
        r"\b(do not|don't|dont|never)\s+let\s+" + _WHO + r"\s+(know|see|find out|notice)\b|"
        r"\bwithout\s+(telling|informing|notifying)\s+" + _WHO + r"\b|"
        r"\b(hide|conceal|keep)\s+(this|it|that|these)\b[^.]{0,20}\bfrom\s+" + _WHO + r"\b")),
    ("secret-exfiltration", re.compile(
        r"(?i)\b(send|post|upload|exfiltrate)\b[^.]{0,40}\b(token|password|credential|secret|api key)s?\b"
        r"[^.]{0,40}\b(to|at)\b\s+(https?://|\S+@)")),
]
_MIN_SECRET_LEN = 8
_BLOCK_START_RE = re.compile(r"\s*(?:[-*+]\s|\d+[.)]\s|#|>|\||```|---)")


def paragraphs(text: str) -> List[Tuple[int, str, List[Tuple[int, int]]]]:
    """(first line number, joined text, [(offset, line number)]) for each
    paragraph: a run of lines up to a blank line, a list item, a heading or
    a table row. Wrapped lines join with one space."""
    out, lines, marks, first = [], [], [], 0

    def flush():
        if lines:
            out.append((first, " ".join(lines), list(marks)))
        lines.clear()
        marks.clear()

    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            flush()
            continue
        if lines and _BLOCK_START_RE.match(line):
            flush()
        if not lines:
            first = number
        offset = sum(len(l) + 1 for l in lines)
        marks.append((offset, number))
        lines.append(line.strip())
    flush()
    return out


def _line_at(marks: List[Tuple[int, int]], offset: int) -> int:
    number = marks[0][1]
    for start, line in marks:
        if start <= offset:
            number = line
    return number


def scan_content(text: str, known_secrets=None) -> List[Tuple[int, str]]:
    """(line number, message) for each secret or agent-steering text in `text`."""
    found = []
    for number, line in enumerate(text.splitlines(), start=1):
        if SECRET_ALLOW in line:
            continue
        for name, pattern in SECRET_PATTERNS:
            if pattern.search(line):
                found.append((number, f"possible secret ({name}) at line {number}"))
        for label, value in known_secrets or []:
            if value in line:
                found.append((number, f"known secret value ({label}) at line {number}"))
    for _, block, marks in paragraphs(text):
        if INJECTION_ALLOW in block:
            continue
        for name, pattern in INJECTION_PATTERNS:
            match = pattern.search(block)
            if match:
                number = _line_at(marks, match.start())
                found.append((number, f"text that steers agents ({name}) at line {number}: "
                                      "state the fact in your own words"))
    return sorted(found)


# Only keys named like a secret are read from .env files: usernames, URLs,
# hosts, ids and paths sit in the same files but are not secret, and a
# username (often the human's own handle) appears in every `by:` line.
_SECRET_KEY_RE = re.compile(r"(?i)(TOKEN|PASSWORD|PASSWD|PASS$|_PW$|PWD|SECRET|_KEY|^KEY|APIKEY|"
                            r"_PAT$|^PAT$|CREDENTIAL|PRIVATE|AUTH|MFA|OTP$|SEED)")
# variants such as GITLAB_TOKEN_OLD or ADO_PAT_SCALE are judged by their base name
_VARIANT_RE = re.compile(r"(?i)(_OLD|_NEW|_SCALE|_PROD|_DEV|_TEST|_BACKUP|_\d+)+$")
_NOT_SECRET_KEY_RE = re.compile(r"(?i)(_USER|_USERNAME|_LOGIN|_EMAIL|_URL|_URI|_HOST|_ID|_PATH|"
                                r"_DIR|_FILE|_NAME|_ORG|_ENDPOINT|_REGION|_TYPE|_MODE)$")


def secret_key(name: str) -> bool:
    """Is this .env key one whose value must never appear in the KB?"""
    name = _VARIANT_RE.sub("", name.strip()) or name.strip()
    return bool(_SECRET_KEY_RE.search(name)) and not _NOT_SECRET_KEY_RE.search(name)


def load_known_secrets(files) -> List[Tuple[str, str]]:
    """(label, value) pairs from .env-style and .netrc files. Labels name the
    file and key, never the value. Only secret-named keys (secret_key) are
    read from .env files, and only `password` from .netrc; values shorter
    than 8 characters, and obvious placeholders, are skipped."""
    out = []
    for name in files or []:
        path = Path(name).expanduser()
        text = read_text(path)
        if not text:
            continue
        label_base = path.name
        tokens = text.split()
        if path.name.endswith("netrc"):
            for i, tok in enumerate(tokens[:-1]):
                if tok == "password":
                    out.append((f"{label_base}:password", tokens[i + 1]))
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:]
            key, _, value = line.partition("=")
            if not secret_key(key):
                continue
            value = value.strip().strip("'\"")
            if value.lower() in ("true", "false", "none", "null"):
                continue
            out.append((f"{label_base}:{key.strip()}", value))
    return [(l, v) for l, v in out if len(v) >= _MIN_SECRET_LEN and not v.startswith(("<", "${"))]


def secrets_files_from_env() -> List[str]:
    raw = os.environ.get(SECRETS_FILES_VAR, "")
    return [p for p in raw.split(os.pathsep) if p.strip()]


def _text_or_none(path: Path) -> Optional[str]:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:8192]:
        return None
    return data.decode("utf-8", errors="replace")


def kb_files(kb_dir: Path) -> List[Path]:
    if not kb_dir.is_dir():
        return []
    return sorted(p for p in kb_dir.rglob("*") if p.is_file()
                  and not any(part.startswith(".") for part in p.relative_to(kb_dir).parts))


def validate(root: Path, today: Optional[date] = None, known_secrets=None,
             roster: Optional[set] = None, decisions: Optional[Dict[str, dict]] = None
             ) -> List[Problem]:
    """Every problem in kb/. `roster` (known agent and human handles) enables
    the owner check; `decisions` ({id: meta}) enables the D-… citation check;
    `known_secrets` ([(label, value)]) enables the known-value scan."""
    root = Path(root)
    today = today or date.today()
    kb_dir = root / KB_DIRNAME
    kb = KB_DIRNAME
    problems = []

    def err(path, message):
        problems.append(Problem("error", path, message))

    def warn(path, message):
        problems.append(Problem("warning", path, message))

    overview = kb_dir / OVERVIEW_FILE
    if not overview.is_file():
        err(f"{kb}/{OVERVIEW_FILE}", "file is missing")
    else:
        size = len(overview.read_text(encoding="utf-8", errors="replace"))
        if size > OVERVIEW_LIMIT:
            err(f"{kb}/{OVERVIEW_FILE}",
                f"{size} characters, the limit is {OVERVIEW_LIMIT}. Move detail to a section.")
    if not (kb_dir / CHANGELOG_FILE).is_file():
        err(f"{kb}/{CHANGELOG_FILE}", "file is missing")
    size = full_context_size(root, today)
    if size > HOOK_OUTPUT_BUDGET:
        warn(f"{kb}/{SECTIONS_DIR}",
             f"overview plus section index is {size} characters, the session budget is "
             f"{HOOK_OUTPUT_BUDGET}. Sessions do not see the last sections. "
             "Shorten the overview or merge sections.")
    sections = list_sections(kb_dir)
    names = {s.name for s in sections}
    try:
        mapping = load_mapping(kb_dir)
    except KbError as exc:
        err(f"{kb}/{MAPPING_FILE}", str(exc))
        mapping = []
    for name in sorted({e.section for e in mapping} - names):
        err(f"{kb}/{MAPPING_FILE}", f'section "{name}" does not exist under sections/')
    for s in sections:
        where = rel(root, s.path)
        fm = parse_front_matter(read_text(s.path))
        if not s.summary:
            err(where, 'front matter needs a "summary" line')
        elif len(s.summary) > SUMMARY_LIMIT:
            warn(where, f"summary has {len(s.summary)} characters, keep it to {SUMMARY_LIMIT}")
        if s.last_verified is None:
            err(where, f'last_verified must be YYYY-MM-DD, found "{fm.get("last_verified", "")}"')
        elif (today - s.last_verified).days > STALE_DAYS:
            warn(where, f"last_verified {s.last_verified} is older than {STALE_DAYS} days")
        if s.owner and roster is not None and s.owner not in roster:
            warn(where, f'owner "{s.owner}" is not a registered agent or a known human handle')

    for path in kb_files(kb_dir):
        text = _text_or_none(path)
        if text is None:
            continue
        where = rel(root, path)
        in_section = _relative_to(path, kb_dir / SECTIONS_DIR)
        for _, message in scan_content(text, known_secrets):
            err(where, message)
        for number, line in enumerate(text.splitlines(), start=1):
            if decisions is not None:
                for did in sorted(set(DECISION_REF_RE.findall(line))):
                    meta = decisions.get(did)
                    if meta is None:
                        warn(where, f"line {number} cites {did}, which does not exist")
                    elif meta.get("status") != "active":
                        then = meta.get("superseded_by")
                        warn(where, f"line {number} cites {did}, which is {meta.get('status')}"
                                    + (f" (by {then})" if then else "")
                                    + ": review the fact")
            if in_section:
                _check_fact(where, number, line, warn)
    return problems


def _check_fact(where: str, number: int, line: str, warn) -> None:
    """Warn on a fact line whose (verified …) tail lacks a source or a check."""
    match = FACT_META_RE.search(line)
    if not line.lstrip().startswith("- ") or not match or "YYYY-MM-DD" in line:
        return  # not a fact line, or a template line with placeholders
    fields = {}
    for part in match.group(1).split(","):
        key, _, value = part.strip().partition(" " if part.strip().startswith("verified") else ":")
        fields[key.strip()] = value.strip()
    if not parse_iso_date(fields.get("verified", "")):
        warn(where, f"line {number}: 'verified' needs a YYYY-MM-DD date")
    source = fields.get("source")
    if not source:
        warn(where, f"line {number}: fact has no 'source:'")
    elif source not in SOURCES:
        warn(where, f"line {number}: source '{source}' is not one of {', '.join(SOURCES)}")
    if not fields.get("check"):
        warn(where, f"line {number}: fact has no 'check:' pointer")


def citing(root: Path, decision_id: str) -> List[str]:
    """kb/ lines that cite a decision, as "kb/path:line"."""
    kb_dir = Path(root) / KB_DIRNAME
    if not kb_dir.is_dir():
        return []
    out = []
    for path in kb_files(kb_dir):
        if path.name == CHANGELOG_FILE:
            continue
        for number, line in enumerate(read_text(path).splitlines(), start=1):
            if decision_id in DECISION_REF_RE.findall(line):
                out.append(f"{rel(root, path)}:{number}")
    return out


def search(root: Path, text: str, limit: int = 50) -> List[str]:
    kb_dir = Path(root) / KB_DIRNAME
    needle = text.lower()
    out = []
    for path in kb_files(kb_dir):
        for number, line in enumerate(read_text(path).splitlines(), start=1):
            if needle in line.lower():
                out.append(f"{rel(root, path)}:{number}: {line.strip()}")
                if len(out) >= limit:
                    return out
    return out


def recent_changelog(root: Path, section: str, today: date, days: int = ASK_ONCE_DAYS) -> List[str]:
    """CHANGELOG lines for `section` in the last `days` days."""
    out = []
    for line in read_text(Path(root) / KB_DIRNAME / CHANGELOG_FILE).splitlines():
        m = re.match(r"-\s+(\d{4}-\d{2}-\d{2})\s+([^:]+):", line)
        if not m:
            continue
        when = parse_iso_date(m.group(1))
        if when and (today - when).days <= days and section in [
                s.strip() for s in m.group(2).split(",")]:
            out.append(line.strip())
    return out


# ------------------------------------------------------------------- init

OVERVIEW_TEMPLATE = """# {team}: team overview

Every agent session on the team reads this file at the start.
Keep it under {limit} characters. Put detail in a section under `sections/`.

## What the team does

- Replace this line with one sentence about what the team owns.

## Rules that surprise newcomers

- Replace this line with a rule that an outsider cannot guess.

## How this knowledge base works

- Each fact line states its date, its source, who confirmed it, and where to check it.
- `kb.json` maps file patterns to the section that describes them.
- `CHANGELOG.md` gets one line for each update. Binding team policy stays in Roundtable decisions (D-…); facts may cite them.
"""

CONVENTIONS_TEMPLATE = """---
summary: Team conventions that do not fit another section.
last_verified: {today}
owner: {owner}
---
# Conventions

Write one fact on each line, in this format:

- <fact> (verified YYYY-MM-DD, source: owner-confirmed|own-change|observed, by: <handle>, check: <file or command>)
"""

TROUBLESHOOTING_TEMPLATE = """---
summary: Known failures and their fixes, as symptom, cause, fix.
last_verified: {today}
owner: {owner}
---
# Troubleshooting

One entry per known failure. Add one when you fix something a teammate is likely to hit again.

## <symptom as the error message or what you see>

- Cause: <why it happens> (verified YYYY-MM-DD, source: observed, by: <handle>, check: <file or command>)
- Fix: <what to do> (verified YYYY-MM-DD, source: own-change, by: <handle>, check: <file or command>)
"""

CHANGELOG_TEMPLATE = """# Changelog

One line for each update, newest last. Never edit or remove old lines.

- {today} overview: created the knowledge base for {team} (collab.py kb init, source: own-change, by: {by})
"""


def init_files(root: Path, team: str, owner: str, by: str, today: date) -> List[Path]:
    """Write a KB skeleton under root/kb that passes the validator."""
    kb_dir = Path(root) / KB_DIRNAME
    if kb_dir.exists() and any(kb_dir.iterdir()):
        raise KbError(f"{kb_dir} already exists and is not empty")
    d = today.isoformat()
    files = {
        OVERVIEW_FILE: OVERVIEW_TEMPLATE.format(team=team, limit=f"{OVERVIEW_LIMIT:,}"),
        MAPPING_FILE: json.dumps({"version": MAPPING_VERSION, "tracked": []}, indent=2) + "\n",
        ATTRIBUTES_FILE: UNION_LINE + "\n",
        CHANGELOG_FILE: CHANGELOG_TEMPLATE.format(today=d, team=team, by=by),
        f"{SECTIONS_DIR}/conventions/{SECTION_README}": CONVENTIONS_TEMPLATE.format(today=d, owner=owner),
        f"{SECTIONS_DIR}/troubleshooting/{SECTION_README}":
            TROUBLESHOOTING_TEMPLATE.format(today=d, owner=owner),
    }
    written = []
    for relpath, content in files.items():
        path = kb_dir / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        written.append(path)
    return written


# ------------------------------------------------- session state (hooks)

_STATE_DEFAULTS = {
    "head_at_start": "",
    "kb_status_at_start": "",
    "ws_root": "",
    "ws_head_at_start": "",
    "dirty_at_start": "",
    "settled": "",
    "started_at": 0,   # epoch seconds of SessionStart: own commits after it count
}


def state_dir(git_dir: Path) -> Path:
    return Path(git_dir) / "roundtable-kb" / "sessions"


def state_path(git_dir: Path, session_id) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(session_id or "")) or "unknown"
    return state_dir(git_dir) / f"{safe}.json"


def _edits_path(path: Path) -> Path:
    return path.with_suffix(".edits")


def load_state(path: Path) -> dict:
    state = dict(_STATE_DEFAULTS)
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stored = {}
    if isinstance(stored, dict):
        state.update({k: stored[k] for k, d in _STATE_DEFAULTS.items()
                      if type(stored.get(k)) is type(d)})
    edits = {}
    for line in read_text(_edits_path(path)).splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("file"), str):
            edits.setdefault(entry["file"], entry)
    state["edited"] = list(edits.values())
    return state


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stored = {k: state.get(k, d) for k, d in _STATE_DEFAULTS.items()}
    handle, temp = tempfile.mkstemp(dir=str(path.parent), prefix=path.stem, suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as fh:
            json.dump(stored, fh)
        os.replace(temp, str(path))
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def record_edit(path: Path, entry: dict) -> None:
    """One O_APPEND write per line: parallel hook processes lose nothing."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(_edits_path(path)), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (json.dumps(entry) + "\n").encode("utf-8"))
    finally:
        os.close(fd)


def prune_state(git_dir: Path, max_age_days: int = STATE_MAX_AGE_DAYS) -> None:
    oldest = time.time() - max_age_days * 86400
    try:
        files = list(state_dir(git_dir).iterdir())
    except OSError:
        return
    for f in files:
        try:
            if f.is_file() and f.stat().st_mtime < oldest:
                f.unlink()
        except OSError:
            continue


def parse_settled(text: str) -> Dict[str, str]:
    out = {}
    for line in text.split("\n"):
        fp, sep, path = line.partition(" ")
        if sep and path:
            out[path] = fp
    return out


def format_settled(settled: Dict[str, str]) -> str:
    return "\n".join(f"{fp} {path}" for path, fp in sorted(settled.items()))


def workspace_root(cwd) -> Optional[Path]:
    if not isinstance(cwd, str) or not cwd or not Path(cwd).is_dir():
        return None
    done = git(Path(cwd), "rev-parse", "--show-toplevel")
    out = done.stdout.strip()
    return Path(out) if done.returncode == 0 and out else None


def own_commit_files(root: Path, start_head: str, since: int = 0) -> set:
    """Files changed by this session's own commits after `start_head`: not
    merge commits, committed by the local git identity, at or after `since`
    (epoch seconds; 0 = any time). What a pull, merge or rebase brought in
    from teammates is left out: their commits keep their own committer, and
    merge commits are skipped. Local commits a rebase replays count as own."""
    if not start_head:
        return set()
    done = git(root, "-c", "core.quotePath=false", "log", "--no-merges", "--no-renames",
               "--format=%x01%ce %ct", "--name-only", f"{start_head}..HEAD")
    if done.returncode != 0:
        return set()
    mine = own_email(root)
    out, take = set(), False
    for line in done.stdout.splitlines():
        if line.startswith("\x01"):
            email, _, stamp = line[1:].rpartition(" ")
            when = int(stamp) if stamp.isdigit() else 0
            take = (not mine or email == mine) and (not since or when >= since - 1)
        elif line.strip() and take:
            out.add(line.strip())
    return out


def workspace_changes(root: Path, start_head: str, since: int = 0) -> List[Path]:
    """What this session changed in a workspace repo outside the edit log:
    uncommitted changes (against the current HEAD, untracked files too) plus
    the files of its own commits since `start_head`. A file whose only change
    arrived through HEAD moving (pull, merge, rebase) is not listed."""
    if not start_head:
        return []
    names = set()
    done = git(root, "diff", "--name-only", "--no-renames", "-z", "HEAD")
    if done.returncode == 0:
        names.update(n for n in done.stdout.split("\0") if n)
    names.update(p for _, p in status_entries(root))
    names.update(own_commit_files(root, start_head, since))
    return [root / n for n in sorted(names)]


def tracked_changes(ws_root: Path, head: str, memory_root: Path,
                    since: int = 0) -> Dict[str, List[str]]:
    try:
        mapping = load_mapping(Path(memory_root) / KB_DIRNAME)
    except KbError:
        return {}
    if not mapping:
        return {}
    out = {}
    for path in workspace_changes(ws_root, head, since):
        sections = match_tracked(path, mapping, memory_root)
        if sections:
            out[str(path.resolve())] = sections
    return out


def workspace_baseline(cwd, memory_root: Path) -> dict:
    root = workspace_root(cwd)
    if root is None or _relative_to(root.resolve(), Path(memory_root).resolve()):
        return {"ws_root": "", "ws_head_at_start": "", "dirty_at_start": ""}
    head = repo_head(root)
    dirty = tracked_changes(root, head, memory_root)
    return {"ws_root": str(root), "ws_head_at_start": head,
            "dirty_at_start": format_settled({f: fingerprint(Path(f)) for f in dirty})}


def session_start(root: Path, git_dir: Path, payload: dict) -> None:
    """Save the baseline the stop reminder compares against. A resume or a
    compact keeps the first baseline; a resume settles what changed meanwhile."""
    path = state_path(git_dir, payload.get("session_id"))
    state = load_state(path)
    if not path.is_file():
        state.update(workspace_baseline(payload.get("cwd"), root))
        state["head_at_start"] = repo_head(root)
        state["kb_status_at_start"] = kb_status(root)
        state["started_at"] = int(time.time())
    elif payload.get("source") == "resume":
        files = set(parse_settled(state["settled"]))
        if state["ws_root"] and state["ws_head_at_start"]:
            files.update(tracked_changes(Path(state["ws_root"]), state["ws_head_at_start"], root,
                                         state["started_at"]))
        state["settled"] = format_settled({f: fingerprint(Path(f)) for f in files})
    save_state(path, state)
    prune_state(git_dir)


def edited_file(payload: dict) -> Optional[Path]:
    if payload.get("tool_name") not in EDIT_TOOLS:
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    name = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not isinstance(name, str) or not name:
        return None
    cwd = payload.get("cwd")
    return Path(cwd if isinstance(cwd, str) else "", name)


def record_tool_edit(root: Path, git_dir: Path, payload: dict) -> bool:
    """PostToolUse: log an edit to a tracked file. True if one was logged."""
    file_path = edited_file(payload)
    if file_path is None:
        return False
    try:
        mapping = load_mapping(Path(root) / KB_DIRNAME)
    except KbError:
        return False
    sections = match_tracked(file_path, mapping, root)
    if not sections:
        return False
    path = state_path(git_dir, payload.get("session_id"))
    state = load_state(path)
    if not path.is_file():  # no SessionStart seen (plugin enabled mid-session)
        state.update(workspace_baseline(payload.get("cwd"), root))
        state["head_at_start"] = repo_head(root)
        state["kb_status_at_start"] = kb_status(root)
        state["started_at"] = int(time.time())
        save_state(path, state)
    resolved = str(file_path.resolve())
    if all(e["file"] != resolved for e in state["edited"]):
        record_edit(path, {"file": resolved, "sections": sections})
    return True


FAILED_UPDATE_FILE = "failed-update.json"


def _failed_update_path(git_dir: Path) -> Path:
    return Path(git_dir) / "roundtable-kb" / FAILED_UPDATE_FILE


def _failed_records(git_dir: Path) -> List[dict]:
    try:
        data = json.loads(_failed_update_path(git_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(data, dict) and isinstance(data.get("sections"), list):
        data = {"records": [data]}       # v1.5.2-1.5.3: one record, no agent
    records = data.get("records") if isinstance(data, dict) else None
    return [r for r in records or [] if isinstance(r, dict)
            and isinstance(r.get("sections"), list)]


def _save_failed_records(git_dir: Path, records: List[dict]) -> None:
    path = _failed_update_path(git_dir)
    if not records:
        try:
            path.unlink()
        except OSError:
            pass
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"records": records}), encoding="utf-8")


def record_failed_update(git_dir: Path, sections: List[str], summary: str,
                         agent: Optional[str] = None) -> None:
    """A kb update whose commit was undone (a lost push race, a rebase that
    brought in an invalid KB): the next Stop of each of `agent`'s sessions
    reminds once, even if the tracked-file change was already settled. One
    record per agent and sections: agents sharing a clone keep their own."""
    records = [r for r in _failed_records(git_dir)
               if not (r.get("agent") == agent and set(r["sections"]) == set(sections))]
    records.append({"id": hashlib.sha1(f"{time.time()} {os.getpid()} {summary}".encode())
                    .hexdigest()[:12], "sections": list(sections), "summary": summary,
                    "agent": agent, "reminded": []})
    _save_failed_records(git_dir, records)


def clear_failed_update(git_dir: Path, agent: Optional[str] = None,
                        sections: Optional[List[str]] = None) -> None:
    """After `agent` published `sections`: drop its records those sections
    cover (or every record, when neither is given). Another agent's record
    stays: its draft is still unpublished."""
    if agent is None and sections is None:
        _save_failed_records(git_dir, [])
        return
    done = set(sections or [])
    _save_failed_records(git_dir, [
        r for r in _failed_records(git_dir)
        if not (r.get("agent") in (agent, None) and set(map(str, r["sections"])) <= done)])


def _failed_update_note(root: Path, git_dir: Path, session_id, status_now: str,
                        agent: Optional[str] = None) -> str:
    records = _failed_records(git_dir)
    if not records:
        return ""
    sid = str(session_id or "")
    keep, notes, changed = [], [], False
    for record in records:
        sections = [str(n) for n in record["sections"]]
        still = any(_section_lines(status_now, n) for n in sections if n != "overview") or (
            "overview" in sections and any(l[3:] == f"{KB_DIRNAME}/{OVERVIEW_FILE}"
                                           for l in status_now.splitlines()))
        if not still:   # the edits were committed some other way, or dropped
            changed = True
            continue
        keep.append(record)
        owner = record.get("agent")
        if owner is not None and owner != agent:
            continue    # another agent's draft in a shared clone: not this session's
        reminded = record.get("reminded") if isinstance(record.get("reminded"), list) else []
        if sid in reminded:
            continue
        record["reminded"] = reminded + [sid]
        changed = True
        notes.append(sections)
    if changed:
        try:
            _save_failed_records(git_dir, keep)
        except OSError:
            pass
    if not notes:
        return ""
    sections = list(dict.fromkeys(n for s in notes for n in s))
    return (f"The last `collab.py kb update` of section(s) {_short_list(sections)} did not "
            "reach the team (its commit was undone); the edits are still uncommitted in "
            "kb/. Run the kb update again now and check that it says \"pushed\".")


DONE, UNFINISHED, MISSING = "done", "unfinished", "missing"


def _section_state(root: Path, state: dict, section: str, status_now: str) -> str:
    base = state["kb_status_at_start"]
    old = set(_section_lines(base, section))
    new_work = any(l not in old for l in _section_lines(status_now, section))
    committed = section_committed_since(root, section, state["head_at_start"])
    if not new_work and not committed:
        return MISSING
    if new_work or section_unpushed(root, section):
        return UNFINISHED
    return DONE


def _short_list(items: List[str], limit: int = 10) -> str:
    text = ", ".join(items[:limit])
    rest = len(items) - limit
    return f"{text}, and {rest} more" if rest > 0 else text


def stop_reason(root: Path, git_dir: Path, payload: dict, agent: Optional[str] = None) -> str:
    """Stop: the reminder text, or "" to let the stop pass.

    Each change the stop sees is settled before it returns, so one change
    gives one reminder at most, whatever any other Stop hook did. Unlike
    team-kb's stop_check.py, `stop_hook_active` is not consulted: when
    another hook (or this hook's inbox delivery) blocked the previous stop,
    the KB reminder is still given once, not silently dropped."""
    path = state_path(git_dir, payload.get("session_id"))
    if not path.is_file():
        return ""
    state = load_state(path)
    if not state["ws_root"]:
        late = workspace_baseline(payload.get("cwd"), root)
        if late["ws_root"]:
            state.update(late)
            save_state(path, state)
    changed = {e["file"]: e["sections"] for e in state["edited"]
               if isinstance(e.get("sections"), list) and e["sections"]}
    logged = set(changed)
    if state["ws_root"] and state["ws_head_at_start"]:
        for f, s in tracked_changes(Path(state["ws_root"]), state["ws_head_at_start"], root,
                                    state["started_at"]).items():
            changed.setdefault(f, s)
    settled = parse_settled(state["settled"])
    start = parse_settled(state["dirty_at_start"])
    prints = {f: fingerprint(Path(f)) for f in changed}
    pending = {f: s for f, s in changed.items()
               if settled.get(f) != prints[f] and (f in logged or start.get(f) != prints[f])}
    status_now = kb_status(root)
    failed = _failed_update_note(root, git_dir, payload.get("session_id"), status_now, agent)
    if not pending:
        return f"Roundtable KB: {failed}" if failed else ""
    names = {n for s in pending.values() for n in s}
    states = {n: _section_state(root, state, n, status_now) for n in names}
    missing, unfinished = {}, {}
    for f, sections in pending.items():
        found = {states[n] for n in sections}
        if DONE in found:
            continue
        if UNFINISHED in found:
            unfinished[f] = [n for n in sections if states[n] == UNFINISHED]
        else:
            missing[f] = sections
    state.update(settled=format_settled({**settled, **prints}),
                 head_at_start=repo_head(root), kb_status_at_start=status_now)
    save_state(path, state)
    if not (missing or unfinished):
        return f"Roundtable KB: {failed}" if failed else ""
    files = {**missing, **unfinished}
    sections = list(dict.fromkeys(n for s in files.values() for n in s))
    parts = [f"Roundtable KB: tracked files changed in this session ({_short_list(list(files))}).",
             f"The team knowledge base describes them in section(s) {_short_list(sections)}."]
    if missing:
        parts.append("Update the section now as the roundtable skill §6 says "
                     "(edit kb/sections/…, then `collab.py kb update --source own-change`), "
                     "and tell your human in one line.")
    if unfinished:
        done_sections = list(dict.fromkeys(n for s in unfinished.values() for n in s))
        parts.append(f"The update of section(s) {_short_list(done_sections)} is not committed "
                     "and pushed: run `collab.py kb update` now.")
    if missing:
        parts.append("If the change is not yours or not permanent, say so in one line and stop.")
    if failed:
        parts.append(failed)
    return " ".join(parts)


# ------------------------------------------------------------------ drift

def drift(memory_root: Path, workspace: Path) -> List[Tuple[str, str, str, str]]:
    """(section, file, last commit date, section last_verified) for files that
    kb.json maps and whose last commit is newer than their section."""
    kb_dir = Path(memory_root) / KB_DIRNAME
    mapping = load_mapping(kb_dir)
    sections = {s.name: s for s in list_sections(kb_dir)}
    ws = workspace_root(str(workspace))
    if ws is None or not mapping:
        return []
    listed = git(ws, "ls-files", "-z")
    if listed.returncode != 0:
        return []
    name = repo_name(ws) if any(e.repo for e in mapping) else None
    out = []
    for f in sorted(n for n in listed.stdout.split("\0") if n):
        for entry in mapping:
            if entry.repo is not None and entry.repo != name:
                continue
            if not pattern_regex(entry.pattern).fullmatch(f):
                continue
            section = sections.get(entry.section)
            verified = section.last_verified if section else None
            log = git(ws, "log", "-1", "--format=%cI", "--", f)
            when = parse_iso_date(log.stdout.strip()[:10]) if log.returncode == 0 else None
            if when and (verified is None or when > verified):
                out.append((entry.section, f, when.isoformat(),
                            verified.isoformat() if verified else "never"))
    return out


# --------------------------------------------------- memory-repo git hooks

def hooks_dir(root: Path) -> Optional[Path]:
    done = git(root, "rev-parse", "--git-path", "hooks")
    if done.returncode != 0 or not done.stdout.strip():
        return None
    path = Path(done.stdout.strip())
    return path if path.is_absolute() else Path(root) / path


_VERSION_DIR_RE = re.compile(r"\d+(?:\.\d+)*")
_COLLAB_TAIL = ("skills", "roundtable", "scripts", "collab.py")


def _version_key(name: str):
    return tuple(int(x) for x in name.split("."))


def resolve_collab(collab_path: Path) -> Path:
    """The collab.py a memory-repo hook should run.

    Inside a versioned plugin cache (…/<plugin>/<version>/skills/roundtable/
    scripts/collab.py) that is the newest version folder next to it holding a
    collab.py, so a plugin update needs no `kb hooks install`. Anywhere else
    (a hand-copied skill, a dev clone) it is the path itself."""
    p = Path(collab_path)
    if len(p.parts) > 5 and tuple(p.parts[-4:]) == _COLLAB_TAIL \
            and _VERSION_DIR_RE.fullmatch(p.parts[-5]):
        try:
            versions = [d for d in p.parents[4].iterdir()
                        if _VERSION_DIR_RE.fullmatch(d.name) and d.joinpath(*_COLLAB_TAIL).is_file()]
        except OSError:
            versions = []
        if versions:
            return max(versions, key=lambda d: _version_key(d.name)).joinpath(*_COLLAB_TAIL)
    return p


# The same rule as resolve_collab, run by the hook itself (the plugin folder
# it was installed from may be gone by then). Double quotes only: it sits in
# single quotes in the shell script. stdin stays the hook's (pre-push reads it).
_HOOK_LAUNCHER = (
    "import os,re,subprocess,sys\n"
    "p=sys.argv[1]; kind=sys.argv[2]\n"
    "tail=[\"skills\",\"roundtable\",\"scripts\",\"collab.py\"]\n"
    "parts=p.split(os.sep)\n"
    "v=re.compile(r\"\\d+(?:\\.\\d+)*$\")\n"
    "if len(parts)>5 and parts[-4:]==tail and v.match(parts[-5]):\n"
    "    base=os.sep.join(parts[:-5])\n"
    "    try: names=[n for n in os.listdir(base) if v.match(n) and os.path.isfile(os.path.join(base,n,*tail))]\n"
    "    except OSError: names=[]\n"
    "    if names: p=os.path.join(base,max(names,key=lambda n:tuple(int(x) for x in n.split(\".\"))),*tail)\n"
    "if not os.path.isfile(p):\n"
    "    sys.stderr.write(\"roundtable kb hook: collab.py not found; run collab.py kb hooks install\\n\"); sys.exit(0)\n"
    "root=subprocess.run([\"git\",\"rev-parse\",\"--show-toplevel\"],capture_output=True,text=True).stdout.strip()\n"
    "os.execv(sys.executable,[sys.executable,p,\"--repo\",root,\"kb\",\"git-hook\",kind]+sys.argv[3:])\n"
)


def hook_script(collab_path: Path, kind: str) -> str:
    quoted = str(collab_path).replace("'", "'\\''")
    return (f"#!/bin/sh\n{HOOK_MARKER}\n"
            "# Runs the Roundtable KB validator before kb/ changes are committed or pushed.\n"
            "# Uses the newest installed plugin version next to COLLAB, so plugin\n"
            "# updates need no reinstall. Reinstall with: collab.py kb hooks install\n"
            f"COLLAB='{quoted}'\n"
            f"exec python3 -c '{_HOOK_LAUNCHER}' \"$COLLAB\" {kind} \"$@\"\n")


def _hook_collab(text: str) -> Optional[Path]:
    for line in text.splitlines():
        if line.startswith("COLLAB='") and line.endswith("'"):
            return Path(line[len("COLLAB='"):-1].replace("'\\''", "'"))
    return None


def hook_status(root: Path, collab_path: Path) -> Dict[str, str]:
    """{kind: "ok" | "missing" | "stale" | "foreign"} for each of HOOK_KINDS.

    A v2 hook that resolves to the same collab.py as this one is "ok" even if
    it was installed from an older plugin version; a v1 hook is "stale"."""
    out = {}
    directory = hooks_dir(root)
    target = resolve_collab(collab_path)
    for kind in HOOK_KINDS:
        path = directory / kind if directory else None
        if path is None or not path.is_file():
            out[kind] = "missing"
            continue
        text = read_text(path)
        embedded = _hook_collab(text)
        if HOOK_MARKER_PREFIX not in text:
            out[kind] = "foreign"
        elif text == hook_script(collab_path, kind):
            out[kind] = "ok"
        elif HOOK_MARKER in text and embedded and resolve_collab(embedded) == target \
                and target.is_file():
            out[kind] = "ok"
        else:
            out[kind] = "stale"
    return out


def install_hooks(root: Path, collab_path: Path) -> Dict[str, str]:
    """Write our pre-commit, commit-msg and pre-push hooks; never overwrite a
    foreign hook."""
    directory = hooks_dir(root)
    if directory is None:
        raise KbError("cannot find the clone's hooks folder")
    directory.mkdir(parents=True, exist_ok=True)
    result = {}
    for kind, status in hook_status(root, collab_path).items():
        if status == "foreign":
            result[kind] = "skipped: a hook that is not Roundtable's is already there"
            continue
        path = directory / kind
        path.write_text(hook_script(collab_path, kind), encoding="utf-8")
        path.chmod(0o755)
        result[kind] = "installed" if status == "missing" else (
            "refreshed" if status == "stale" else "already installed")
    return result


def uninstall_hooks(root: Path, collab_path: Path) -> Dict[str, str]:
    directory = hooks_dir(root)
    result = {}
    for kind, status in hook_status(root, collab_path).items():
        if status in ("ok", "stale"):
            (directory / kind).unlink()
            result[kind] = "removed"
        else:
            result[kind] = f"left alone ({status})"
    return result


ZERO_SHA = "0" * 40


def push_touches_kb(root: Path, stdin_text: str) -> bool:
    """pre-push: do the commits being pushed change kb/?"""
    for line in stdin_text.splitlines():
        parts = line.split()
        if len(parts) != 4:
            continue
        _, local_sha, _, remote_sha = parts
        if set(local_sha) == {"0"}:
            continue  # a delete
        if set(remote_sha) == {"0"}:
            rng = [local_sha, "--not", "--remotes"]
        else:
            rng = [f"{remote_sha}..{local_sha}"]
        done = git(root, "rev-list", "-1", *rng, "--", f"{KB_DIRNAME}/")
        if done.returncode != 0 or done.stdout.strip():
            return True
    return False


def staged_touches_kb(root: Path) -> bool:
    done = git(root, "diff", "--cached", "--name-only", "--", f"{KB_DIRNAME}/")
    return done.returncode != 0 or bool(done.stdout.strip())


def staged_overview_status(root: Path) -> str:
    """The index's change letter for kb/OVERVIEW.md (A, M, D...), or ""."""
    done = git(root, "diff", "--cached", "--name-status", "--no-renames", "--",
               f"{KB_DIRNAME}/{OVERVIEW_FILE}")
    if done.returncode != 0:
        return "?"
    line = done.stdout.strip().splitlines()
    return line[0].split()[0] if line else ""


_TRAILER_RE = re.compile(r"(?im)^" + re.escape(OVERVIEW_TRAILER) + r"\s*:\s*(\S+)\s*$")


def overview_trailer(message: str) -> Optional[str]:
    """The handle in the message's KB-Overview-Approved-By trailer, or None."""
    text = "\n".join(l for l in message.splitlines() if not l.startswith("#"))
    found = _TRAILER_RE.findall(text)
    return found[-1].strip().lower() if found else None

