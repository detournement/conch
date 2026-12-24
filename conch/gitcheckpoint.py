"""Turn-level git checkpoints: every code-writing turn leaves a restorable
snapshot, without ever touching the user's branch, index, stash, or history.

Each turn that runs a worktree-mutating tool records two snapshots: a
``before`` one, taken lazily just before the first such tool executes, and
an ``after`` one at the end of the turn when the worktree changed. ``/undo``
restores the newest ``before`` snapshot — the state before the last turn
that ran commands — and ``/checkpoint restore <#>`` reaches any entry.

Mechanism (plumbing only, chosen for non-invasiveness):

- a TEMPORARY index file (``GIT_INDEX_FILE``) is seeded from HEAD, then
  ``git add -A`` captures the worktree — tracked and untracked files,
  with ``.gitignore`` respected for free and likely-secret paths
  excluded at add time via pathspec magic (so a restore can never
  delete or rewrite a secret file the snapshot deliberately skipped);
- ``git write-tree`` + ``git commit-tree -p HEAD`` mint a snapshot
  commit that lives only under ``refs/conch/checkpoints/<millis>``;
- restore uses ``git restore --worktree --overlay`` with a private index
  (files created after the snapshot are left alone). Rewind instead
  reverses only paired changes, after checking for intervening edits.

The refs namespace is pruned to ``git_checkpoint_limit`` (default 20).
Everything here is best-effort: any git or temporary-file failure degrades
to "no checkpoint this turn", never a broken turn.
"""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

REF_PREFIX = "refs/conch/checkpoints"

# Paths never captured in a checkpoint, matched with git's own icase
# glob pathspec magic against the full path. Deliberately name-shaped
# and conservative: the cost of excluding is only "not checkpointed",
# while a match keeps secret bytes out of the object store refs.
SECRET_PATHSPECS = (
    ".env", "**/.env", ".env.*", "**/.env.*",
    "*.pem", "**/*.pem", "*.key", "**/*.key",
    "*.p12", "**/*.p12", "*.pfx", "**/*.pfx",
    "id_rsa*", "**/id_rsa*", "id_ed25519*", "**/id_ed25519*",
    "id_ecdsa*", "**/id_ecdsa*",
    "credentials", "**/credentials", "credentials.json",
    "**/credentials.json", ".netrc", "**/.netrc",
    "*.keystore", "**/*.keystore",
)

_EXCLUDES = tuple(f":(exclude,glob,icase){spec}" for spec in SECRET_PATHSPECS)

_SNAPSHOT_IDENT = {
    "GIT_AUTHOR_NAME": "conch checkpoint",
    "GIT_AUTHOR_EMAIL": "checkpoint@conch.local",
    "GIT_COMMITTER_NAME": "conch checkpoint",
    "GIT_COMMITTER_EMAIL": "checkpoint@conch.local",
}

# Commit subjects encode the checkpoint kind so `list()` can tell a
# pre-turn snapshot from a post-turn one without extra state files.
_BEFORE_PREFIX = "conch checkpoint [before]: "
_AFTER_PREFIX = "conch checkpoint: "


def _subject_prefix(kind: str) -> str:
    return _BEFORE_PREFIX if kind == "before" else _AFTER_PREFIX


def _parse_subject(subject: str) -> Tuple[str, str]:
    if subject.startswith(_BEFORE_PREFIX):
        return "before", subject[len(_BEFORE_PREFIX):]
    if subject.startswith(_AFTER_PREFIX):
        return "after", subject[len(_AFTER_PREFIX):]
    return "after", subject


@dataclass(frozen=True)
class Change:
    path: str
    before: Tuple[str, str]  # Git mode and object id; zeros mean absent
    after: Tuple[str, str]


@dataclass(frozen=True)
class RestorePlan:
    """Immutable, path-limited post-turn → pre-turn diff, not a checkout."""
    changes: Tuple[Change, ...]
    post_tree: str
    pre_tree: str
    stats: Tuple[str, ...]


def matches_file(root: str, path: str, expected: Tuple[str, str]) -> bool:
    """Match a repo-relative path to (Git mode, blob id), without following
    symlinks, accepting stat-only matches or applying lossy clean filters."""
    mode, blob = expected
    target = root
    parts = path.split("/")
    if any(part.casefold() in ("", ".", "..", ".git") for part in parts):
        raise ValueError("Unsafe checkpoint path.")
    for part in parts:
        target = os.path.join(target, part)
        try:
            info = os.lstat(target)
        except FileNotFoundError:
            return mode == "000000"
        if stat.S_ISLNK(info.st_mode):
            return False
    if not stat.S_ISREG(info.st_mode) or mode not in ("100644", "100755"):
        return False
    if bool(info.st_mode & stat.S_IXUSR) != (mode == "100755"):
        return False
    digest = hashlib.new("sha256" if len(blob) == 64 else "sha1")
    digest.update(f"blob {info.st_size}\0".encode("ascii"))
    with open(target, "rb") as stream:
        for chunk in iter(lambda: stream.read(128 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest() == blob


class GitCheckpoints:
    def __init__(self, config: dict, cwd: Optional[str] = None):
        self._config = config
        self._cwd = cwd or os.getcwd()
        self._root: Optional[str] = None
        self._root_checked = False

    # -- plumbing helpers ---------------------------------------------------

    def _git_bytes(self, *args: str, env: Optional[Dict[str, str]] = None,
                   timeout: int = 30, data: Optional[bytes] = None) -> Optional[bytes]:
        full_env = dict(os.environ)
        full_env.update(_SNAPSHOT_IDENT)
        full_env["GIT_OPTIONAL_LOCKS"] = "0"
        if env:
            full_env.update(env)
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=self.repo_root() or self._cwd,
                capture_output=True, input=data, timeout=timeout,
                env=full_env,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        return proc.stdout

    def _git(self, *args: str, env: Optional[Dict[str, str]] = None,
             timeout: int = 30) -> Optional[str]:
        out = self._git_bytes(*args, env=env, timeout=timeout)
        return out.decode("utf-8", "replace") if out is not None else None

    def repo_root(self) -> Optional[str]:
        if self._root_checked:
            return self._root
        self._root_checked = True
        try:
            proc = subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=self._cwd, capture_output=True, text=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode == 0:
            self._root = proc.stdout.strip() or None
        return self._root

    def enabled(self) -> bool:
        from .config import get_bool

        if not get_bool(self._config, "git_checkpoints", default=True):
            return False
        return self.repo_root() is not None

    def _head(self) -> Optional[str]:
        out = self._git("rev-parse", "--verify", "-q", "HEAD")
        return out.strip() if out else None

    # -- change detection ----------------------------------------------------

    def fingerprint(self) -> str:
        """Cheap digest of the worktree state (HEAD + porcelain status).
        Equal fingerprints across a turn mean the turn wrote nothing."""
        head = self._head() or "unborn"
        status = self._git("status", "--porcelain=v1", "-z") or ""
        digest = hashlib.sha1(
            (head + "\x00" + status).encode("utf-8", "replace")
        ).hexdigest()
        return digest

    # -- snapshot ------------------------------------------------------------

    def _last(self) -> Optional[Dict[str, str]]:
        entries = self.list()
        return entries[-1] if entries else None

    def snapshot(self, label: str, kind: str = "after", *,
                 paired: Optional[Dict[str, str]] = None) -> Optional[Dict[str, str]]:
        """Record one checkpoint; returns ``{sha, ref, stat}`` or None
        (disabled, nothing new, or any git or temporary-file failure).

        ``kind="after"`` (the post-turn snapshot) is skipped when the tree
        equals the previous checkpoint. ``kind="before"`` is the pre-turn
        snapshot taken just before a turn's first worktree-mutating tool
        runs; it is never deduplicated, because ``/undo`` means "the state
        before the last turn that ran commands" and must find exactly that
        entry even when the worktree had not moved since the last one.

        With an explicit ``paired`` before checkpoint, compare only to
        that snapshot (not another session's latest). Return that exact
        object on no changes, reserving None for capture failure."""
        if kind not in ("before", "after"):
            raise ValueError(f"unknown checkpoint kind {kind!r}")
        root = self.repo_root()
        if not root or not self.enabled():
            return None
        head = self._head()
        try:
            with tempfile.TemporaryDirectory(prefix="conch-ckpt-") as tmp:
                index = os.path.join(tmp, "index")
                env = {"GIT_INDEX_FILE": index}
                if head:
                    if self._git("read-tree", "HEAD", env=env) is None:
                        return None
                else:
                    if self._git("read-tree", "--empty", env=env) is None:
                        return None
                if self._git("add", "-A", "--", ".", *_EXCLUDES, env=env) is None:
                    return None
                tree = (self._git("write-tree", env=env) or "").strip()
        except OSError as exc:
            print(f"  \033[33m⚠ Git checkpoint skipped: {exc}\033[0m",
                  file=sys.stderr)
            return None
        if not tree:
            return None
        if kind == "after":
            last = paired or self._last()
            if last:
                last_tree = (self._git("rev-parse", f"{last['sha']}^{{tree}}") or "").strip()
                if last_tree == tree:
                    return paired  # same tree; no new checkpoint
            elif head:
                head_tree = (self._git("rev-parse", "HEAD^{tree}") or "").strip()
                if head_tree == tree:
                    return None  # worktree is clean; HEAD already has it
        from .conversations import _scrub_text

        subject = _scrub_text(label or "turn")
        subject = "".join(c for c in subject if c.isprintable()).strip()[:200]
        message = _subject_prefix(kind) + (subject or "turn")
        commit_args = ["commit-tree", tree, "-m", message]
        if head:
            commit_args += ["-p", head]
        sha = (self._git(*commit_args) or "").strip()
        if not sha:
            return None
        ref = self._fresh_ref()
        if ref is None or self._git("update-ref", ref, sha, "") is None:
            return None
        self._prune()
        base = head or (self._git("hash-object", "-t", "tree", "/dev/null") or "").strip()
        stat = ""
        if base:
            stat = (self._git("diff", "--shortstat", base, sha) or "").strip()
        return {"sha": sha, "ref": ref, "kind": kind,
                "stat": stat or "no diff vs HEAD"}

    def _fresh_ref(self) -> Optional[str]:
        """A millisecond-stamped ref name not already in use (two snapshots
        inside one millisecond — a before/after pair on a fast turn — must
        not overwrite each other)."""
        taken = {e["ref"] for e in self.list()}
        stamp = int(time.time() * 1000)
        for offset in range(1000):
            ref = f"{REF_PREFIX}/{stamp + offset:013d}"
            if ref not in taken:
                return ref
        return None

    def _prune(self) -> None:
        from .config import get_int

        limit = max(1, get_int(self._config, "git_checkpoint_limit", 20))
        entries = self.list()
        for entry in entries[:-limit] if len(entries) > limit else []:
            self._git("update-ref", "-d", entry["ref"])

    # -- inspection / restore -------------------------------------------------

    def list(self) -> List[Dict[str, str]]:
        out = self._git(
            "for-each-ref", "--sort=refname",
            "--format=%(refname)%09%(objectname)%09%(contents:subject)",
            REF_PREFIX,
        )
        entries: List[Dict[str, str]] = []
        for line in (out or "").splitlines():
            parts = line.split("\t", 2)
            if len(parts) < 2:
                continue
            kind, label = _parse_subject(parts[2] if len(parts) > 2 else "")
            entries.append({
                "ref": parts[0], "sha": parts[1], "label": label, "kind": kind,
            })
        return entries

    def latest(self, kind: Optional[str] = None) -> Optional[Dict[str, str]]:
        """Newest checkpoint, optionally of one kind ("before"/"after")."""
        for entry in reversed(self.list()):
            if kind is None or entry["kind"] == kind:
                return entry
        return None

    def worktree_matches(self, sha: str) -> bool:
        """True when restoring *sha* would change nothing: every path in
        the snapshot already has the snapshot's content in the worktree.
        (Files created after the snapshot are irrelevant — restore leaves
        them alone.)"""
        try:
            with tempfile.TemporaryDirectory(prefix="conch-ckpt-") as tmp:
                env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
                return (self._git("read-tree", sha, env=env) is not None
                        and self._git("diff", "--quiet", sha, "--", ".", *_EXCLUDES,
                                      env=env) is not None)
        except OSError:
            return False

    def _is_checkpoint(self, sha: str) -> bool:
        return any(e["sha"] == sha for e in self.list())

    def diff_stat(self, sha: str) -> str:
        if not self._is_checkpoint(sha):
            return "not a conch checkpoint"
        head = self._head()
        base = head or ""
        out = self._git("diff", "--stat", base, sha) if base else None
        return (out or "").strip() or "(no diff vs HEAD)"

    def restore(self, sha: str) -> Tuple[bool, str]:
        """Write a checkpoint's tree back into the worktree.

        Only conch checkpoint refs are restorable; the user's index and
        branch are untouched (files land as uncommitted modifications),
        and files created after the snapshot are left in place."""
        if not self._is_checkpoint(sha):
            return False, "not a conch checkpoint (see /checkpoint list)"
        try:
            with tempfile.TemporaryDirectory(prefix="conch-ckpt-") as tmp:
                env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
                if self._git("restore", "--worktree", "--overlay", "--source", sha,
                             "--", ".", *_EXCLUDES, env=env) is None:
                    return False, "git restore failed"
        except OSError:
            return False, "could not create a temporary git index"
        return True, (
            "worktree restored from checkpoint (uncommitted; review with "
            "git status / git diff)"
        )

    # -- turn-scoped rewind --------------------------------------------------

    def _changes(self, before: str, after: str):
        raw = self._git_bytes("diff-tree", "-r", "-z", "--raw", "--no-abbrev",
                              "--no-commit-id", "--no-renames", "--ignore-submodules=none",
                              before, after, "--", ".", *_EXCLUDES)
        if raw is None:
            raise ValueError("Cannot read checkpoint changes.")
        fields = iter(raw.split(b"\0"))
        for header in fields:
            if not header:
                break
            old_mode, new_mode, old_id, new_id, _ = header[1:].decode("ascii").split()
            path = os.fsdecode(next(fields))
            if any(mode not in ("000000", "100644", "100755")
                   for mode in (old_mode, new_mode)):
                raise ValueError(f"Cannot safely rewind a symlink or submodule: {path!r}")
            yield Change(path, (old_mode, old_id), (new_mode, new_id))

    def _partial_tree(self, changes, side: str, index: str) -> str:
        """Build a tree containing *only* the affected paths, never an
        endpoint snapshot that would include edits made between turns."""
        entries = bytearray()
        for change in changes:
            mode, blob = getattr(change, side)
            if mode != "000000":
                entries.extend(f"{mode} {blob}\t".encode("ascii"))
                entries.extend(os.fsencode(change.path))
                entries.append(0)
        env = {"GIT_INDEX_FILE": index}
        if self._git_bytes("update-index", "-z", "--index-info", env=env,
                           data=entries) is None:
            raise ValueError("Cannot prepare rewind index.")
        tree = self._git("write-tree", env=env)
        if not tree:
            raise ValueError("Cannot prepare rewind tree.")
        return tree.strip()

    def plan_rewind(self, pairs: List[Tuple[dict, dict]]) -> RestorePlan:
        """Compose chronological pairs. A gap on the same file is an edit
        outside those turns. Never silently revert through such a gap."""
        if not self.enabled():
            raise ValueError("Git checkpoints are off or this is not a Git worktree.")
        live = {(entry["ref"], entry["sha"], entry["kind"]) for entry in self.list()}
        paths: Dict[str, Change] = {}
        for before, after in pairs:
            for snap, kind in ((before, "before"), (after, "after")):
                if (snap.get("ref"), snap.get("sha"), kind) not in live:
                    raise ValueError("A required checkpoint has expired or changed.")
            for change in self._changes(before["sha"], after["sha"]):
                prior = paths.get(change.path)
                if prior:
                    if prior.after != change.before:
                        raise ValueError(f"Edited between turns: {change.path!r}")
                    change = Change(change.path, prior.before, change.after)
                paths[change.path] = change
        changes = tuple(c for c in paths.values() if c.before != c.after)
        if not changes:
            raise ValueError("No recorded file changes in these turns.")
        for change in changes:
            if not matches_file(self.repo_root(), change.path, change.after):
                raise ValueError(f"Modified outside these turns: {change.path!r}")
        with tempfile.TemporaryDirectory(prefix="conch-ckpt-") as tmp:
            post = self._partial_tree(changes, "after", os.path.join(tmp, "post"))
            pre = self._partial_tree(changes, "before", os.path.join(tmp, "pre"))
        raw = self._git_bytes("diff", "--no-renames", "--no-textconv", "--no-ext-diff",
                              "--numstat", "-z", post, pre)
        if not raw:
            raise ValueError("Cannot preview file changes.")
        stats = []
        for record in raw.rstrip(b"\0").split(b"\0"):
            added, removed, name = record.split(b"\t", 2)
            path = os.fsdecode(name)
            change = paths[path]
            old, new = change.after[0], change.before[0]
            action = "delete" if new == "000000" else "create" if old == "000000" else "modify"
            count = ("binary" if added == b"-" else f"+{added.decode()} −{removed.decode()}")
            if action == "modify" and old != new:
                count += f" · {old} → {new}"
            stats.append(f"{action:<6}  {path!r}  {count}")
        return RestorePlan(changes, post, pre, tuple(stats))

    def apply_rewind(self, plan: RestorePlan, *, reverse: bool = False) -> None:
        """Apply one path-limited patch, without --index or a checkout.
        Reverse is for compensation if persisting a combined rewind fails."""
        source, target = plan.post_tree, plan.pre_tree
        if reverse:
            source, target = target, source
        patch = self._git_bytes("diff", "--binary", "--no-color", "--no-renames",
                                "--no-ext-diff", "--no-textconv", "--src-prefix=a/",
                                "--dst-prefix=b/", source, target)
        if not patch:
            raise ValueError("Cannot prepare rewind patch.")
        with tempfile.TemporaryDirectory(prefix="conch-ckpt-") as tmp:
            env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
            for change in plan.changes:
                expected = change.before if reverse else change.after
                if not matches_file(self.repo_root(), change.path, expected):
                    raise ValueError(f"Changed since preview: {change.path!r}")
            if self._git_bytes("apply", "--whitespace=nowarn", "-", data=patch,
                               env=env) is None:
                raise ValueError("Cannot apply rewind patch. Check permissions and git status.")
