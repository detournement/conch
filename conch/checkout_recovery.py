"""Prepare Git integration elsewhere; publish only a reversible tracked-file delta.

A private copy of this module is also the recovery program. Keep its rollback
path independent of the installed package, environment and checkout sources.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile


class _Refused(RuntimeError):
    pass


def _directory(root: Path) -> Path:
    from .update import _git_path
    path = _git_path(root, "conch-checkout")
    return path.parent.resolve() / path.name


def helper_path(root: Path) -> Path:
    """Absolute, generation-specific command target for the environment journal."""
    directory = _directory(root.resolve())
    name = (directory / "current").read_text()
    if not name.startswith("update-") or Path(name).name != name or (directory / name).is_symlink():
        raise _Refused("Unsafe checkout recovery location.")
    return directory / name / "rollback.py"


@contextmanager
def _locked(directory):
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise _Refused("Unsafe checkout recovery directory; expected a private directory.")
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _Refused("Another checkout update or rollback is running.") from None
        yield
    finally:
        os.close(fd)


def _write(path, data):
    stream = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stream.name, path)
    finally:
        Path(stream.name).unlink(missing_ok=True)


def _fingerprint(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    digest = hashlib.sha256()
    if stat.S_ISLNK(info.st_mode):
        digest.update(os.fsencode(os.readlink(path)))
    elif stat.S_ISREG(info.st_mode):
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(128 * 1024), b""):
                digest.update(block)
    else:
        raise _Refused("An update path collides with a directory or special file.")
    return f"{info.st_mode}:{digest.hexdigest()}"


def _path(root, name):
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts or ".git" in relative.parts or "\n" in name:
        raise _Refused("Unsafe checkout update path.")
    path = root / relative
    if path.parent.resolve() != path.parent:
        raise _Refused("An update path crosses a symlink; move it before updating.")
    for parent in path.parents:
        if parent == root:
            break
        if parent.exists() and not parent.is_dir():
            raise _Refused("An update directory collides with a file; move conflicting work before updating.")
        if (parent / ".git").exists():
            raise _Refused("An update path collides with a nested checkout.")
    return path


def _changes(root, old, new):
    from .update import _git
    raw = _git(root, "diff", "--name-status", "--no-renames", "-z", old, new, "--")
    fields = raw.stdout.split("\0")
    return dict(zip(fields[1::2], fields[::2]))


def _tracked_delta(root, scratch, before, after):
    """Carry the real index forward in scratch, merging only overlapping edits."""
    from .update import _git
    changes = _changes(root, before["head"], after["head"])
    staged = _changes(root, before["head"], before["index"])
    unstaged = _git(root, "diff", "--name-only", "--no-renames", "-z",
                    "--ignore-submodules=none").stdout.split("\0")
    if changes.keys().isdisjoint(staged) and changes.keys().isdisjoint(unstaged):
        # The two-tree merge leaves unrelated staged edits in the index
        # without stashing local file contents.
        if staged:
            _git(scratch, "read-tree", before["index"])
            _git(scratch, "read-tree", "-i", "-m", before["head"], after["head"])
        return changes

    # Git stash create can capture an untracked replacement of a staged
    # deletion even without -u. Never pass such a checkout through it.
    if any(kind == "D" and os.path.lexists(root / path) for path, kind in staged.items()):
        raise _Refused("Move untracked replacements of staged deletions before merging overlapping edits.")
    # Unlike stash push, create never cleans the checkout or writes refs/stash.
    stash = _git(root, "stash", "create").stdout.strip()
    if not stash:
        raise _Refused("Could not preserve overlapping edits; check for dirty submodules.")
    _git(scratch, "stash", "apply", "--index", stash)
    before["work"] = stash
    after["work"] = _git(scratch, "stash", "create").stdout.strip() or after["head"]
    return _changes(root, before["work"], after["work"])


def _prepare(root, scratch, original, target, ahead, strategy):
    from .update import _git, _head, _integrate_checkout
    flags = _git(root, "ls-files", "-v", "-z").stdout.split("\0")
    if any(item and (item[0].islower() or item[0] == "S") for item in flags):
        raise _Refused("Clear assume-unchanged and skip-worktree flags before updating; work may be hidden.")
    branch = _git(root, "symbolic-ref", "HEAD").stdout.strip()
    if _git(root, "diff", "--diff-filter=A", "--name-only", "-z").stdout:
        raise _Refused("Finish staging intent-to-add paths before updating.")
    before = dict(head=original, index=_git(root, "write-tree").stdout.strip())
    _integrate_checkout(scratch, target, ahead, strategy)
    after = dict(head=_head(scratch))
    changes = _tracked_delta(root, scratch, before, after)
    after["index"] = _git(scratch, "write-tree").stdout.strip()
    files = []
    parents = set()
    for name, change in changes.items():
        path = _path(root, name)
        if change == "A" and os.path.lexists(path):
            raise _Refused("Untracked file collision; move conflicting work before updating.")
        old = _fingerprint(path)
        new = _fingerprint(_path(scratch, name))
        if (old is None) != (change == "A") or (new is None) != (change == "D"):
            raise _Refused("Checkout changed during preparation; refusing to overwrite local work.")
        for parent in path.parents:
            if parent.exists():
                break
            parents.add(str(parent.relative_to(root)))
        files.append((name, old, new))
    dirty = _git(root, "diff", "--name-only", "--no-renames", "-z", "--ignore-submodules=none",
                 before.get("work", original), "--").stdout.split("\0")
    if not changes.keys().isdisjoint(dirty):
        raise _Refused("Checkout changed or contains a dirty submodule; save that work before updating.")
    return dict(root=str(root), branch=branch, before=before, after=after,
                files=files, parents=sorted(parents, reverse=True))


def _move(root, generation, state, git, *, reverse):
    """Validate the entire transition before writing. A partial move is reversible."""
    stage = generation / "stage"
    if (generation.parent.parent / "index.lock").exists():
        raise _Refused("Git index.lock exists; ensure other Git operations have finished.")
    before, after = state["before"], state["after"]
    if reverse:
        before, after = after, before
    branch = state["branch"]
    head = git(root, "rev-parse", "HEAD").stdout.strip()
    index = git(root, "write-tree").stdout.strip()
    if (git(root, "symbolic-ref", "HEAD").stdout.strip() != branch
            or (head != before["head"] and not (reverse and head == after["head"]))
            or (index != before["index"] and not (reverse and index == after["index"]))):
        raise _Refused("Branch, HEAD or staged work changed; refusing to overwrite later work.")
    if reverse:
        # Check that Git can still restore the previous revision before moving
        # any files. An old rebase may have been pruned by explicit maintenance.
        git(root, "cat-file", "-e", after["head"])
        git(root, "cat-file", "-e", after["index"])
    moves = []
    for number, (name, old, new) in enumerate(state["files"]):
        path = _path(root, name)
        backup = generation / str(number)
        current = _fingerprint(path)
        if reverse:
            if current == old:
                continue
            if old is None and stage.exists():
                # An interrupted link may have lost a race with an untracked
                # file. Only unlink a file we demonstrably installed ourselves.
                source = stage / name
                if not source.exists() and not source.is_symlink():
                    raise _Refused("Incomplete staging checkout; inspect the interrupted update.")
                if not os.path.samestat(path.lstat(), source.lstat()):
                    continue
            if old is not None and _fingerprint(backup) != old:
                raise _Refused("Missing or changed recovery file; refusing to overwrite local work.")
            # A kill between moving the original aside and linking its replacement.
            if current != new and (current is not None or not stage.exists()):
                raise _Refused("An updated file has later edits; save those edits before rollback.")
        elif current != old:
            raise _Refused("Checkout changed during update; refusing to overwrite local work.")
        moves.append((path, backup, old, new))
    for path, backup, old, new in moves:
        if reverse:
            if old is None:
                path.unlink()
            else:
                os.replace(backup, path)
        else:
            if old is not None:
                os.replace(path, backup)
            if new is not None:
                path.parent.mkdir(parents=True, exist_ok=True)
                # Never overwrite a newly appeared untracked path.
                os.link(stage / path.relative_to(root), path, follow_symlinks=False)
    if reverse:
        for name in state["parents"]:
            path = _path(root, name)
            if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
                path.rmdir()
    if index != after["index"]:
        git(root, "read-tree", "-i", "-m", index, after["index"])
    if head != after["head"]:
        git(root, "update-ref", "-m", "conch update", branch, after["head"], head)


def _recover(generation, git, expected_root=None):
    if (generation / "restored").exists():
        return
    journal = generation / "pending"
    if not journal.exists():
        journal = generation / "complete"
    state = json.loads(journal.read_bytes())
    root = Path(state["root"])
    if (expected_root is not None and root != expected_root
            or Path(git(root, "rev-parse", "--show-toplevel").stdout.strip()).resolve() != root):
        raise _Refused("Recovery journal belongs to a different checkout.")
    _move(root, generation, state, git, reverse=True)
    if (generation / "stage").exists():
        git(root, "worktree", "remove", "--force", str(generation / "stage"))
    journal.rename(generation / "restored")
    print(f"Restored checkout {state['before']['head'][:12]} and local work.")


def rollback(root: Path) -> None:
    """Undo the most recent checkout update, including an interrupted one."""
    from .update import _git, UpdateError
    try:
        generation = helper_path(root).parent
        with _locked(generation.parent):
            _recover(generation, _git, root.resolve())
    except (_Refused, OSError, ValueError) as exc:
        raise UpdateError(f"Checkout rollback failed: {exc}") from None


def _command(generation):
    return "python3 -I " + shlex.quote(str(generation / "rollback.py"))


@contextmanager
def checkout(root: Path, strategy: str = "merge", check: bool = False, *, expected_commit=None):
    """Integrate, then keep the previous checkout recoverable through activation."""
    from .update import _git, update_checkout, UpdateError
    root = root.resolve()
    if check:
        yield update_checkout(root, strategy=strategy, check=True, expected_commit=expected_commit)
        return
    if not (root / ".git").exists() or (root / ".git").is_symlink():
        raise UpdateError("Not a safe root Git checkout; refusing to update another repository.")
    generation = None

    def integrate(root, original, target, ahead, strategy):
        nonlocal generation
        generation = Path(tempfile.mkdtemp(prefix="update-", dir=directory))
        scratch = generation / "stage"
        _git(root, "worktree", "add", "--quiet", "--detach", str(scratch), original)
        try:
            state = _prepare(root, scratch, original, target, ahead, strategy)
            _write(generation / "rollback.py", Path(__file__).read_bytes())
            _write(generation / "pending", json.dumps(state).encode())
            _write(directory / "current", generation.name.encode())
        except BaseException:
            _git(root, "worktree", "remove", "--force", str(scratch))
            raise
        print(f"Standalone checkout rollback: {_command(generation)}", flush=True)
        _move(root, generation, state, _git, reverse=False)
        _git(root, "worktree", "remove", "--force", str(scratch))
        print(f"Checkout updated: {original[:12]} -> {state['after']['head'][:12]}.")
        return True

    try:
        directory = _directory(root)
        directory.mkdir(mode=0o700, exist_ok=True)
        with _locked(directory):
            if (directory / "current").exists():
                last = helper_path(root).parent
                if (last / "pending").exists():
                    raise UpdateError(f"Interrupted checkout update. Run `{_command(last)}` before retrying.")
            try:
                changed = update_checkout(root, strategy=strategy, _integrate=integrate, expected_commit=expected_commit)
                yield changed
            except BaseException:
                if generation is not None:
                    if (generation / "pending").exists():
                        try:
                            _recover(generation, _git, root)
                        except (RuntimeError, OSError, KeyboardInterrupt, ValueError) as exc:
                            raise UpdateError(f"Checkout recovery needs attention: {exc}\n"
                                              f"Retry with `{_command(generation)}`.") from None
                    elif not (generation / "complete").exists():
                        shutil.rmtree(generation)
                raise
            if changed:
                # The caller has activated the environment. A bookkeeping
                # failure here must not independently revert its source files.
                try:
                    (generation / "pending").rename(generation / "complete")
                except OSError:
                    raise UpdateError("Checkout activated, but could not finish its recovery journal. "
                                      f"Standalone rollback: {_command(generation)}") from None
    except _Refused as exc:
        raise UpdateError(str(exc)) from None


def _standalone_git(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    result = subprocess.run(["git", "-C", str(root), *args], env=env, capture_output=True,
                            text=True, timeout=180)
    if result.returncode:
        raise _Refused(f"git {args[0]} failed; inspect git status before retrying.")
    return result


if __name__ == "__main__":
    try:
        folder = Path(__file__).resolve().parent
        with _locked(folder.parent):
            _recover(folder, _standalone_git)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
        sys.exit(f"Checkout rollback failed: {error}")
