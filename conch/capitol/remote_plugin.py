"""Works' origin-bound remote client, workflow starts and pack adapters."""

from __future__ import annotations

from functools import partial

from ..plugins import plugin_owner, register_extension
from ..remote import ApprovalAction, ChannelIntake, RemoteContext, RemoteTool
from . import REMOTE_START_KIND
from .packs.manifest import FlowPack, PackError
from .packs.registry import load_pack_dir, pack_dirs, user_packs_dir


def _client(ctx: RemoteContext):
    from .tool import CapitolSessionClient

    msg = ctx.message
    return CapitolSessionClient(
        ctx.config,
        remote_origin={"channel": msg.channel, "thread_id": msg.thread_id,
                       "sender": msg.sender},
        approvals=ctx.approvals,
        notify=lambda text, tid: ctx.interrupt(text, msg.channel, tid),
    )


def _start(ctx: RemoteContext, request_id: int, entry: dict, verb: str) -> str:
    from .tool import consume_capitol_start

    return consume_capitol_start(request_id, entry, verb, ctx.config)


register_extension("remote_tool", "capitol_control", RemoteTool("works", _client))
register_extension("approval", REMOTE_START_KIND, ApprovalAction("works", _start))


def register_pack(plugin: str, pack: FlowPack, *, flow_factory=None) -> None:
    """The supplying plugin owns the intake and every approval for this pack."""
    if not pack.intake("channel_message"):
        return
    if flow_factory is None:
        from .packs.engine import PackChannelFlow

        flow_factory = partial(PackChannelFlow, pack)

    def flow(ctx):
        from .plugin import _configured

        if not _configured(ctx.config):
            return None
        return flow_factory(ctx.config, ctx.approvals, ctx.notify)

    def intake(ctx):
        current = flow(ctx)
        return current.handle_message(ctx.message) if current else None

    def approve(ctx, request_id, entry, verb):
        current = flow(ctx)
        if not current or current.pack.digest != pack.digest:
            return f"Approval #{request_id}: pack unavailable or changed; nothing was done."
        return current.handle_approval(request_id, entry, verb, ctx.message)

    def reissue(ctx):
        current = flow(ctx)
        if current and current.pack.digest == pack.digest:
            return current.reissue_expired(ctx.message)
        return None

    register_extension("channel", pack.name, ChannelIntake(plugin, intake))
    action = ApprovalAction(
        plugin, approve, reissue, revision=pack.digest,
        dependencies=() if plugin == "works" else ("works",),
    )
    for kind in pack.approval_kinds():
        register_extension("approval", kind, action)


def _register_user_packs() -> None:
    # Other plugins register their own packs. A malformed user manifest must
    # not disable Works; pack diagnostics report those files independently.
    user_root = user_packs_dir()
    for directory in pack_dirs():
        if directory.parent != user_root:
            continue
        try:
            pack = load_pack_dir(directory)
        except (PackError, OSError):
            continue
        kinds = pack.approval_kinds()
        if (len(set(kinds)) != len(kinds) or plugin_owner("channel", pack.name)
                or any(not k or k == "command" or plugin_owner("approval", k) for k in kinds)):
            continue
        register_pack("works", pack)


_register_user_packs()
