"""Validated flow packs from active plugins and locally compiled workflows.

Installed pack data is part of the trusted plugin digest. A same-named
user directory must not replace it, even across disable/re-enable.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict, List

from ...plugins import extensions
from .manifest import FlowPack, PackError, load_pack_data

MANIFEST_NAME = "pack.json"


def user_packs_dir() -> Path:
    root = Path(
        os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
    )
    return root / "conch" / "packs"


def pack_dirs() -> List[Path]:
    """Installed packs first; user packs can add names, not shadow them."""
    found = dict(extensions("flow_pack"))
    root = user_packs_dir()
    if root.is_dir():
        for entry in sorted(root.iterdir()):
            if entry.name not in found and (entry / MANIFEST_NAME).is_file():
                found[entry.name] = entry
    return list(found.values())


def load_pack_dir(directory: Path) -> FlowPack:
    manifest_path = Path(directory) / MANIFEST_NAME
    try:
        data = json.loads(manifest_path.read_text())
    except FileNotFoundError:
        raise PackError(f"no {MANIFEST_NAME} in {directory}") from None
    except (ValueError, OSError) as exc:
        raise PackError(
            f"pack manifest {manifest_path} is not valid JSON: {exc}"
        ) from None
    pack = load_pack_data(data, source=str(directory))
    if pack.name != Path(directory).name:
        raise PackError(
            f"pack directory {Path(directory).name!r} does not match "
            f"manifest pack.name {pack.name!r} (failing closed)"
        )
    # Older installations could copy this pack into the user directory.
    # Such a copy must not restore disabled intake or claim its approvals.
    if (manifest_path.parent.parent == user_packs_dir()
            and (pack.name == "ebay-listing" or "ebay_publish" in pack.approval_kinds()
                 or pack.state_file == "ebay_pilot.json")):
        raise PackError("reserved flow pack: enable the eBay plugin instead")
    return pack


def load_pack(name: str) -> FlowPack:
    """Load a validated pack by name."""
    for directory in pack_dirs():
        if directory.name == name:
            return load_pack_dir(directory)
    raise PackError(
        f"no pack named {name!r} in active plugins or {user_packs_dir()}"
    )


def list_packs() -> List[FlowPack]:
    """Load every discoverable pack (fail closed on a broken manifest)."""
    return [load_pack_dir(directory) for directory in pack_dirs()]


def list_pack_errors() -> Dict[str, str]:
    """Manifest problems by pack directory name (for the pack surface)."""
    problems: Dict[str, str] = {}
    for directory in pack_dirs():
        try:
            load_pack_dir(directory)
        except PackError as exc:
            problems[directory.name] = str(exc)
    return problems
