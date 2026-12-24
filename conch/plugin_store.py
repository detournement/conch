"""Non-executing plugin inspection and atomic, digest-pinned activation.

The private state file is the commit point. Until it is replaced even a fully
staged and validated upgrade is invisible to readers. Keep one rollback target;
never store user data or credentials in the disposable snapshot directories.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import keyword
import os
import re
import shutil
import stat
import subprocess
import tempfile
import warnings
from contextlib import contextmanager
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from urllib.parse import urlsplit

from .conversations import _atomic_write_text
from .plugins import API_VERSION

_NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]*"
_CAPABILITY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]*@[1-9][0-9]*")
_DESCRIPTOR = {"name", "version", "description", "api", "native", "package",
               "requires", "provides", "permissions", "supervises"}
_NATIVE_ACCESS = "native Python (full host access)"
_DIRECTORY = "https://github.com/detournement/conch-plugins.git"


def state_path() -> Path:
    base = Path(os.environ.get("XDG_DATA_HOME", ""))
    if not base.is_absolute():
        base = Path.home() / ".local/share"
    return base / "conch/plugins/state.json"


def _json(path: Path) -> dict:
    from .plugin_claude import _json as read_object
    try:
        return read_object(path)  # Includes duplicate-key rejection.
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"Invalid JSON in {path.name}: {exc}") from exc


def _relative(relative: str) -> Path:
    if (not isinstance(relative, str) or not relative or Path(relative).is_absolute()
            or "\\" in relative or "\0" in relative or ".." in Path(relative).parts
            or any(part.lower() == ".git" for part in Path(relative).parts)):
        raise ValueError(f"Expected a path inside the plugin root: {relative!r}")
    return Path(relative)


def _inside(root: Path, relative: str) -> Path:
    path = root
    for part in _relative(relative).parts:
        path /= part
        if path.is_symlink():
            raise ValueError(f"Unsafe plugin path (symlink or .git): {relative!r}")
    return path


def _run_git(dest: Path, *args: str) -> str:
    # Don't inherit a checkout's hooks, credential helpers, URL rewrites,
    # filters, environment-based git config or interactive authentication.
    env = {"PATH": os.defpath, "HOME": str(dest.parent), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
           "GIT_ALLOW_PROTOCOL": "https"}

    try:
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "http.followRedirects=false", *args],
            cwd=dest, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            check=True, timeout=90,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"Plugin Git {args[0]} failed: {exc}") from exc
    return result.stdout.decode().strip()


def _git(url: str, revision: str, dest: Path) -> Path:
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment or "\\" in url or not url.isprintable()):
        raise ValueError("Git plugins require an HTTPS URL without credentials or query")
    if not re.fullmatch(r"[0-9a-fA-F]{40}", revision):
        raise ValueError("Pin the Git source to a full commit: https://host/repo.git#<40 hex digits>")
    dest.mkdir()
    _run_git(dest, "init", "--quiet", "--template=")
    _run_git(dest, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--depth=1", url, revision)
    if _run_git(dest, "rev-parse", "--verify", "FETCH_HEAD^{commit}") != revision.lower():
        raise ValueError("Fetched Git commit does not match the requested pin")
    _run_git(dest, "checkout", "--quiet", "--detach", revision.lower())
    return dest


def _source(source: str, dest: Path) -> tuple[Path, str, str]:
    """Return source tree, stable locator and default plugin name."""
    if source.startswith("python:"):
        from .plugin_runner import entrypoint_source
        dest.mkdir()
        entrypoint_source(source, dest)
        return dest, source, source[len("python:"):]
    if "://" in source:
        url, _, pin = source.partition("#")
        revision, colon, subdir = pin.partition(":")
        root = _git(url, revision, dest)
        name = Path(urlsplit(url).path).name.removesuffix(".git")
        if colon:
            root = _inside(root, subdir)
            name = root.name
        return root, source, name
    if not source:
        raise ValueError("Specify a plugin source")
    root = Path(source).expanduser()
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"Expected a plugin directory, not a link or file: {root}")
    root = root.resolve()
    return root, str(root), root.name


def _market_source(entry: dict) -> str:
    kind = entry.get("source")
    if kind not in ("github", "url", "git-subdir"):
        raise ValueError(f"Unsupported marketplace source: {kind!r}")
    url = entry.get("repo" if kind == "github" else "url")
    pin = entry.get("sha", entry.get("ref"))
    if not isinstance(url, str) or not isinstance(pin, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", pin):
        raise ValueError("Marketplace Git entries require a repository and pinned sha")
    if kind == "github" or (kind == "git-subdir" and "://" not in url):
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", url):
            raise ValueError("Expected a GitHub owner/repository")
        url = "https://github.com/" + url
    if not url.startswith("https://") or "#" in url:
        raise ValueError("Marketplace Git entries require HTTPS")
    locator = f"{url}#{pin}"
    if kind == "git-subdir":
        path = entry.get("path")
        if not isinstance(path, str) or not path:
            raise ValueError("Missing marketplace git-subdir path")
        locator += ":" + path
    return locator


def _marketplace(market: str, work: Path):
    if market.startswith("python:"):
        raise ValueError("Expected a marketplace directory or pinned Git source")
    base, locator, _ = _source(market, work / "market")
    index = _json(_inside(base, ".claude-plugin/marketplace.json"))
    entries = index.get("plugins")
    if not isinstance(entries, list):
        raise ValueError("Expected a marketplace plugins array")
    return base, locator, entries, index.get("metadata", {})


def browse(query: str = "", source: str = "") -> tuple[str, list[dict]]:
    """Read only the index. Resolve a moving branch only for explicit default discovery."""
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        if not source:
            remote = _run_git(work, "ls-remote", "--exit-code", "--refs", _DIRECTORY, "refs/heads/main")
            match = re.fullmatch(r"([0-9a-f]{40})\trefs/heads/main", remote)
            if not match:
                raise ValueError("Cannot identify the Conch directory commit")
            source = f"{_DIRECTORY}#{match[1]}"
        _, locator, entries, _ = _marketplace(source, work)
        result = []
        names = set()
        term = query.casefold()
        for entry in entries:
            name = entry.get("name") if isinstance(entry, dict) else None
            if not isinstance(name, str) or not re.fullmatch(_NAME, name) or name in names:
                raise ValueError("Expected unique plugin names in marketplace")
            names.add(name)
            fields = [entry.get(key, "") for key in ("version", "description", "category")]
            if any(not isinstance(s, str) or (s and not s.isprintable()) for s in fields):
                raise ValueError(f"Invalid directory metadata for {name}")
            if term in " ".join([name, *fields]).casefold():
                result.append(entry)
        return locator, result


def _resolve(source: str, work: Path) -> tuple[Path, str, str, str, dict]:
    name, at, market = source.partition("@")
    if not at or not re.fullmatch(_NAME, name):
        root, locator, name = _source(source, work / "source")
        return root, locator, locator, name, {}
    base, locator, entries, metadata = _marketplace(market, work)
    matches = [p for p in entries if isinstance(p, dict) and p.get("name") == name]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one marketplace entry named {name}")
    entry = matches[0]
    target = entry.get("source")
    if isinstance(target, str):
        if not target.startswith("./") and target != ".":
            if not isinstance(metadata, dict) or "pluginRoot" not in metadata:
                raise ValueError("Relative marketplace paths must start with ./ or declare metadata.pluginRoot")
            base = _inside(base, metadata["pluginRoot"])
        root = _inside(base, target)
        if "://" in locator:
            resolved = locator.partition("#")[0] + "#" + locator.partition("#")[2].partition(":")[0]
            resolved += ":" + str(root.relative_to(work / "market"))
        else:
            resolved = str(root)
    elif isinstance(target, dict):
        root, resolved, _ = _source(_market_source(target), work / "source")
    else:
        raise ValueError("Missing marketplace source")
    return root, f"{name}@{locator}", resolved, name, entry


def _copy_tree(root: Path, dest: Path) -> None:
    if not root.is_dir() or root.is_symlink() or dest.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Invalid or recursive plugin directory: {root}")
    dest.mkdir(mode=0o700)
    # Open by directory descriptor so a link swapped in during a local copy
    # cannot smuggle another file (or an entire directory) into the snapshot.
    def failed(exc: OSError) -> None:
        raise exc

    for directory, dirs, files, fd in os.fwalk(root, onerror=failed):
        out = dest / Path(directory).relative_to(root)
        for name in dirs + files:
            mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
            if stat.S_ISLNK(mode):
                raise ValueError(f"Plugin symlinks are not supported: {name}")
            if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                raise ValueError(f"Not a regular plugin file: {name}")
        dirs[:] = [d for d in dirs if d.lower() not in (".git", "__pycache__")]
        for name in dirs:
            (out / name).mkdir(mode=0o700)
        for name in files:
            if name.lower() == ".git" or name.lower().endswith((".pyc", ".pyo")):
                continue
            if name.lower() == ".gitmodules":
                raise ValueError("Plugin Git submodules are not supported")
            with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as src:
                mode = os.fstat(src.fileno()).st_mode
                if not stat.S_ISREG(mode):
                    raise ValueError(f"Not a regular plugin file: {name}")
                with (out / name).open("xb") as target:
                    shutil.copyfileobj(src, target)
                    os.fchmod(target.fileno(), 0o500 if mode & 0o111 else 0o400)


def _digest(root: Path, *, freeze: bool = False) -> str:
    """Frame paths, types, execute bits, sizes and bytes unambiguously."""
    digest = hashlib.sha256()

    def visit(path: Path) -> None:
        info = path.lstat()
        directory = stat.S_ISDIR(info.st_mode)
        if not directory and not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Unsafe snapshot path: {path}")
        if freeze and directory:
            # Moving between parents requires write access to the moved
            # directory itself on macOS. Seal its root right after rename.
            if path != root:
                path.chmod(0o500)
        elif info.st_mode & 0o277:
            raise ValueError(f"Snapshot is not private and read-only: {path}")
        digest.update(b"D" if directory else b"X" if info.st_mode & 0o100 else b"F")
        digest.update(os.fsencode(path.relative_to(root)) + b"\0")
        if directory:
            for child in sorted(path.iterdir()):
                visit(child)
        else:
            digest.update(info.st_size.to_bytes(8, "big"))
            with path.open("rb") as handle:
                for block in iter(lambda: handle.read(128 * 1024), b""):
                    digest.update(block)

    visit(root)
    return digest.hexdigest()


def _labels(data: dict, key: str) -> list[str]:
    values = data.get(key, [])
    if not isinstance(values, list) or any(not isinstance(x, str) or not x.strip() or not x.isprintable() for x in values):
        raise ValueError(f"{key} must be an array of non-empty strings")
    if key in ("requires", "provides") and any(not _CAPABILITY.fullmatch(x) for x in values):
        raise ValueError(f"{key} must use versioned capabilities, e.g. plan@1")
    return list(dict.fromkeys(values))


def _package(value: str) -> str:
    if not isinstance(value, str) or not value.isidentifier() or keyword.iskeyword(value):
        raise ValueError("Expected a simple Python package identifier")
    return value


def _declarations(stage: Path, spec: dict, digest: str) -> dict:
    native = spec.get("native", "")
    if native != "":
        path = _inside(stage, native)
        if path.suffix != ".py" or not path.is_file():
            raise ValueError(f"Missing native Python module: {native}")
        native = str(path.relative_to(stage))
    return {
        "native": native, "package": _package(spec.get("package", "_plugin_" + digest[:16])),
        "provides": _labels(spec, "provides"), "requires": _labels(spec, "requires"),
        "supervises": _labels(spec, "supervises"),
        "api": spec.get("api") if type(spec.get("api")) is int else None,
    }


def _stage(source: str, work: Path) -> dict:
    from .plugin_claude import inspect_components

    root, locator, resolved, fallback, entry = _resolve(source, work)
    stage = work / "snapshot"
    _copy_tree(root, stage)
    descriptor = stage / "conch-plugin.json"
    spec = _json(descriptor) if descriptor.exists() else {}
    manifest_file = stage / ".claude-plugin/plugin.json"
    unsupported = [f"Unknown conch-plugin.json field: {key}" for key in sorted(spec.keys() - _DESCRIPTOR)]
    if manifest_file.exists():
        manifest = _json(manifest_file)
        overlays = entry.keys() - {"name", "version", "source", "category", "strict", "tags", "metadata",
                                  "relevance", "description", "displayName", "author", "homepage", "repository",
                                  "license", "keywords", "defaultEnabled"}
        if overlays:
            unsupported.append("Marketplace manifest overlays: " + ", ".join(sorted(overlays)))
    else:
        manifest = {k: v for k, v in entry.items() if k not in {"source", "category", "strict", "tags", "metadata", "relevance"}}
        if entry:
            # Bind the entry's executable fields to the digest even though
            # the upstream plugin has no manifest of its own.
            manifest_file.parent.mkdir(exist_ok=True)
            manifest_file.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
            manifest_file.chmod(0o400)
    name = spec.get("name", manifest.get("name", fallback))
    if not isinstance(name, str) or not re.fullmatch(_NAME, name):
        raise ValueError(f"Invalid plugin name: {name!r}")
    if manifest.get("name", name) != name or entry.get("name", name) != name:
        raise ValueError("Plugin and marketplace names do not match")
    manifest["name"] = name
    version = spec.get("version", manifest.get("version", entry.get("version", "unversioned")))
    if not isinstance(version, str) or not version.strip() or not version.isprintable():
        raise ValueError("Expected a plugin version string")
    if descriptor.exists() and (type(spec.get("api")) is not int or spec["api"] != API_VERSION):
        unsupported.append(f"conch-plugin.json requires api: {API_VERSION}")
    permissions = _labels(spec, "permissions")
    digest = _digest(stage, freeze=True)
    declarations = _declarations(stage, spec, digest)
    if declarations["native"]:
        permissions.append(_NATIVE_ACCESS)
    dependencies = manifest.get("dependencies", [])
    if not isinstance(dependencies, list) or not all(isinstance(d, str) and re.fullmatch(_NAME, d) for d in dependencies):
        unsupported.append(f"Claude dependencies require bare plugin names, not {dependencies!r}")
        dependencies = []
    components = inspect_components(stage, manifest)
    return {
        "name": name, "version": version, "source": locator, "resolved_source": resolved,
        "description": spec.get("description", manifest.get("description", "")),
        "digest": digest, "enabled": False, "manifest": manifest,
        **declarations, "dependencies": dependencies,
        "permissions": sorted(set(permissions + components["permissions"])),
        "unsupported": unsupported + components["unsupported"],
        "components": components,
    }


@contextmanager
def _errors():
    try:
        yield
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Plugin store: {exc}") from exc


def inspect_plugin(source: str) -> dict:
    with _errors(), tempfile.TemporaryDirectory() as tmp:
        return _stage(source, Path(tmp))


@contextmanager
def lifecycle_lock():
    """Serialize mutations and job admission; readers see one atomic state."""
    with _errors():
        directory = state_path().parent
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if directory.is_symlink() or directory.stat().st_uid != os.getuid():
            raise ValueError("Unsafe plugin store ownership")
        directory.chmod(0o700)
        fd = os.open(directory / "lock", os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield


def _validate_record(parent: Path, name: str, record: dict) -> None:
    """Validate the index before graph construction, without opening a snapshot.

    Keep deletion and rollback possible even when a snapshot has disappeared.
    Before activation _verify also checks declarations against the pinned files.
    """
    def invalid() -> ValueError:
        return ValueError(f"Invalid installed plugin record: {name!r}")
    if not isinstance(record, dict) or record.get("name") != name or not re.fullmatch(_NAME, name):
        raise invalid()
    for key in ("digest", "version", "source", "resolved_source", "package"):
        if not isinstance(record.get(key), str) or not record[key]:
            raise invalid()
    if (not re.fullmatch("[0-9a-f]{64}", record["digest"])
            or record.get("root") != str(parent / record["digest"])
            or not record["version"].isprintable()
            or not isinstance(record.get("enabled"), bool)
            or not isinstance(record.get("manifest"), dict)
            or record["manifest"].get("name") != name
            or "api" not in record or (record["api"] is not None and type(record["api"]) is not int)):
        raise invalid()
    _package(record["package"])
    native = record.get("native")
    if native != "" and _relative(native).suffix != ".py":
        raise invalid()
    for key in ("requires", "provides", "dependencies", "permissions", "unsupported", "supervises"):
        if not isinstance(record.get(key), list) or not all(isinstance(s, str) for s in record[key]):
            raise invalid()
    for key in ("requires", "provides"):
        if _labels(record, key) != record[key]:
            raise invalid()
    if not all(re.fullmatch(_NAME, dep) for dep in record["dependencies"]):
        raise invalid()
    if not record["unsupported"] and record["manifest"].get("dependencies", []) != record["dependencies"]:
        raise invalid()
    if record["enabled"] and (record["unsupported"] or (native and record["api"] != API_VERSION)):
        raise invalid()


def _state() -> dict:
    path = state_path()
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {"current": {}, "previous": {}}
    parent = path.parent.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o077):
        raise ValueError("Unsafe plugin store permissions")
    state = _json(path)
    for section in ("current", "previous"):
        if not isinstance(state.get(section), dict):
            raise ValueError("Invalid plugin state")
        for name, record in state[section].items():
            _validate_record(path.parent, name, record)
    return state


def list_plugins() -> list[dict]:
    with _errors():
        return list(_state()["current"].values())


def _graph(records: dict, *, strict: bool) -> dict:
    providers = {}
    for name, record in records.items():
        for cap in record["provides"]:
            choices = providers.setdefault(cap, [])
            if strict and choices:
                raise ValueError(f"Conflicting providers of {cap}: {choices[0]}, {name}")
            choices.append(name)
    edges = {}
    for name, record in records.items():
        needs = set()
        for cap in record["requires"]:
            choices = providers.get(cap, ())
            if len(choices) == 1:
                needs.add(choices[0])
            elif strict:
                raise ValueError(f"{name} requires an enabled provider of {cap}")
        if not record["unsupported"]:
            for dep in record["dependencies"]:
                market = record["source"].removeprefix(name + "@")
                if dep in records and (market == record["source"] or records[dep]["source"] == dep + "@" + market):
                    needs.add(dep)
                elif strict:
                    raise ValueError(f"{name} requires enabled plugin {dep} from the same source")
        edges[name] = needs
    try:
        order = TopologicalSorter(edges).static_order()
        return {name: edges[name] for name in order}
    except CycleError as exc:
        raise ValueError("Plugin dependency cycle: " + " -> ".join(exc.args[1])) from exc


def _verify(record: dict) -> None:
    root = Path(record["root"])
    if _digest(root) != record["digest"]:
        raise ValueError(f"Snapshot digest mismatch for {record['name']}")
    descriptor = root / "conch-plugin.json"
    spec = _json(descriptor) if descriptor.exists() else {}
    declarations = _declarations(root, spec, record["digest"])
    manifest_file = root / ".claude-plugin/plugin.json"
    manifest = _json(manifest_file) if manifest_file.exists() else {}
    manifest.setdefault("name", record["name"])
    if ((record["enabled"] and descriptor.exists() and declarations["api"] != API_VERSION)
            or manifest != record["manifest"] or spec.get("name", record["name"]) != record["name"]
            or spec.get("version", manifest.get("version", record["version"])) != record["version"]
            or any(record[key] != value for key, value in declarations.items())
            or not set(_labels(spec, "permissions")).issubset(record["permissions"])
            or (declarations["native"] and _NATIVE_ACCESS not in record["permissions"])):
        raise ValueError(f"Declarations do not match the pinned snapshot for {record['name']}")


def _active(current: dict, *, startup: bool = False) -> list[dict]:
    records = {name: r for name, r in current.items() if r["enabled"]}
    good = {}
    for name, deps in _graph(records, strict=True).items():
        record = records[name]
        try:
            if not deps.issubset(good):
                raise ValueError("A dependency failed integrity checks")
            _verify(record)
        except (ValueError, OSError) as exc:
            if not startup:
                raise
            warnings.warn(f"Skipping plugin {name}: {exc}", RuntimeWarning)
        else:
            good[name] = record
    return list(good.values())


def active_plugins() -> list[dict]:
    with _errors():
        return _active(_state()["current"], startup=True)


def _discard(path: Path) -> None:
    # Only directories need write permission to unlink their contents.
    if path.is_symlink():
        path.unlink()
        return
    for directory, _, _ in os.walk(path):
        os.chmod(directory, 0o700)
    shutil.rmtree(path)


@contextmanager
def _transaction():
    with lifecycle_lock():
        state = _state()
        path = state_path()
        try:
            yield state
            _atomic_write_text(path, json.dumps(state, sort_keys=True))
        finally:
            # Reclaim failed stages and interrupted upgrades against *committed*
            # references only. A digest can be shared by manifestless plugins.
            try:
                saved = _state()
                live = {r["digest"] for key in ("current", "previous") for r in saved[key].values()}
                for snapshot in path.parent.iterdir():
                    if snapshot.name not in live and re.fullmatch("[0-9a-f]{64}|stage-.*", snapshot.name):
                        _discard(snapshot)
            except (OSError, ValueError) as exc:
                warnings.warn(f"Plugin snapshot cleanup failed: {exc}", RuntimeWarning)


def _installed(state: dict, name: str) -> dict:
    if name not in state["current"]:
        raise ValueError(f"Plugin not installed: {name}")
    return state["current"][name]


def _idle(record: dict) -> None:
    from .plugin_runner import busy
    if busy(record):
        raise ValueError(f"{record['name']} has active jobs; finish or cancel them first")


def _replace(state: dict, record: dict, trust: bool) -> dict:
    name = record["name"]
    current = state["current"]
    old = current.get(name)
    if old and old["enabled"]:
        if not trust:
            raise ValueError(f"Updating enabled plugin {name} requires fresh --trust")
        _idle(old)
    if old and old["digest"] != record["digest"]:
        state["previous"][name] = old
    record["enabled"] = bool(trust)
    if trust and record["unsupported"]:
        raise ValueError("Unsupported: " + "; ".join(record["unsupported"]))
    _validate_record(state_path().parent, name, record)
    current[name] = record
    _graph(current, strict=False)
    if trust:
        from .plugin_runner import validate_activation
        active = _active(current)
        validate_activation(record, active)
        _verify(record)
    return record


def install(source: str, *, trust: bool = False, update: bool = False) -> dict:
    with _transaction() as state:
        current = state["current"]
        expected = current.get(source) if update else None
        if expected:
            source = expected["source"]
        parent = state_path().parent
        with tempfile.TemporaryDirectory(dir=parent, prefix="stage-") as tmp:
            work = Path(tmp)
            record = _stage(source, work)
            name = record["name"]
            if expected and name != expected["name"]:
                raise ValueError("Plugin update changed its name")
            if update:
                old = _installed(state, name)
                if old["digest"] == record["digest"] and old["source"] == record["source"] and (old["enabled"] or not trust):
                    _verify(old)
                    return old
            elif name in current:
                raise ValueError(f"{name} already installed from {current[name]['source']}; use update")
            dest = parent / record["digest"]
            record["root"] = str(dest)
            if dest.exists():
                _verify(record)
            else:
                (work / "snapshot").rename(dest)
                dest.chmod(0o500)
            return _replace(state, record, trust)


def enable(name: str, *, trust: bool = False) -> dict:
    if not trust:
        raise ValueError("Enabling a plugin requires explicit --trust")
    with _transaction() as state:
        return _replace(state, _installed(state, name), trust)


def disable(name: str) -> dict:
    with _transaction() as state:
        record = _installed(state, name)
        if record["enabled"]:
            _idle(record)
            record["enabled"] = False
            _graph({n: r for n, r in state["current"].items() if r["enabled"]}, strict=True)
        return record


def rollback(name: str, *, trust: bool = False) -> dict:
    with _transaction() as state:
        _installed(state, name)
        if name not in state["previous"]:
            raise ValueError(f"No previous version of {name}")
        record = state["previous"][name]
        _verify(record)
        return _replace(state, record, trust)


def uninstall(name: str) -> dict:
    with _transaction() as state:
        record = _installed(state, name)
        for other, deps in _graph(state["current"], strict=False).items():
            if name in deps:
                raise ValueError(f"{other} depends on {name}; uninstall {other} first")
        _idle(record)
        del state["current"][name]
        _graph({n: r for n, r in state["current"].items() if r["enabled"]}, strict=True)
        state["previous"].pop(name, None)
        record["enabled"] = False
        return record
