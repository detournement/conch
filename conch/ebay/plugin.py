"""eBay integration: install only alongside the Works runtime."""

from pathlib import Path

from ..capitol.remote_plugin import register_pack
from ..plugins import (
    SlashCommand,
    register_daemon_service,
    register_extension,
    register_folder_handler,
    register_slash_command,
)
from . import status_plugin  # noqa: F401  (registers status credentials)
from .channel_flow import ChannelListingFlow
from .folder_intake import pack_folder_handler_factory
from .listing import ebay_pack, run_ebay_command
from .status_export import StatusExporterService


def _golden_scenarios():
    from tests import capitol_golden_scenarios

    return capitol_golden_scenarios


pack = ebay_pack()
register_extension("flow_pack", pack.name, Path(pack.source))
register_extension("pack_acceptance", pack.name, _golden_scenarios)
register_pack("ebay", pack, flow_factory=ChannelListingFlow)
register_extension("works_agent", "ebay agent", "ebay_agent")
register_folder_handler("pack", pack_folder_handler_factory)
register_daemon_service(StatusExporterService)
register_slash_command(SlashCommand(
    "/ebay",
    "/ebay <photo...> [-- notes]",
    "Draft a sandbox listing from photos and approve it for publication",
    run_ebay_command,
    help_lines=(
        "  \033[1m/ebay <photo...> [-- notes]\033[0m  Draft and approve a sandbox eBay listing from photos\n",
    ),
))
