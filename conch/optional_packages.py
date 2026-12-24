"""Local evidence collection does not depend on a workflow plugin."""
from typing import List, Optional


def capture_status(config: dict) -> str:
    from .config import get_bool

    if not get_bool(config, "capture_enabled", False):
        return "disabled — /install capture enables local evidence capture"
    folder = config.get("capture_email_folder")
    return "enabled — sessions, missions, history" + (f", email: {folder}" if folder else "")


def setup_capture(config: dict, args: Optional[List[str]] = None) -> None:
    from .config import set_config_values

    args = [str(value).lower() for value in (args or [])]
    if args and args != ["browser"]:
        print(
            f"\n  \033[31mUnknown capture step {args[0]!r}.\033[0m "
            "\033[2mUse /install capture or /install capture browser."
            "\033[0m\n"
        )
        return
    updates = {"capture_enabled": "true"}
    if args == ["browser"]:
        from .kernel.browser_capture import (
            install_extension_files,
            install_native_host,
        )

        extension = install_extension_files()
        outcome = install_native_host(
            str(config.get("capture_browser_extension_id") or "")
        )
        updates["capture_browser"] = "true"
        print(f"\n  Browser extension files: {extension}")
        for browser, path in sorted(outcome["written"].items()):
            print(f"    {browser:<9} {path}")
    path = set_config_values(updates)
    config.update(updates)
    print(f"\n  \033[1;32m✓ Capture enabled.\033[0m \033[2m({path})\033[0m")
