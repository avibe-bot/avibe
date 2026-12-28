"""Owner-terminal enrollment commands for local Surfaces."""

from __future__ import annotations

import asyncio
import json
import sys

from core import surface_v1 as wire


def add_surface_parser(subparsers) -> None:
    surface = subparsers.add_parser("surface", help="Manage locally linked Surfaces")
    commands = surface.add_subparsers(dest="surface_command", required=True)
    invite = commands.add_parser("invite", help="Issue a one-use invitation")
    invite.add_argument("--kind", choices=sorted(wire.KINDS), required=True)
    invite.add_argument("--name", required=True, help="The Surface display name")
    invite.add_argument("--bot", default="main", help="Set the routing target. Defaults to the main Bot.")
    invite.add_argument("--credential-digest", required=True, help="The SHA-256 digest supplied by the Surface")
    rotate = commands.add_parser("rotate", help="Invite an existing Surface to replace its credential")
    rotate.add_argument("surface_id")
    rotate.add_argument("--credential-digest", required=True, help="The new SHA-256 digest supplied by the Surface")
    revoke = commands.add_parser("revoke", help="End the selected Surface link")
    revoke.add_argument("surface_id")


def cmd_surface(args) -> int:
    from vibe.authorization import current_invocation_authority
    from vibe.internal_client import InternalServerUnavailable, surface_request

    if current_invocation_authority() is not None:
        print("surface: use the local Owner terminal", file=sys.stderr)
        return 1
    action = args.surface_command
    if action == "invite":
        path = "/invitations"
        data = {"kind": args.kind, "display_name": args.name, "bot": args.bot,
                "credential_digest": args.credential_digest}
    else:
        if not wire.SURFACE_ID.fullmatch(args.surface_id):
            print("surface: invalid Surface ID", file=sys.stderr)
            return 1
        path = f"/links/{args.surface_id}/{'rotation' if action == 'rotate' else 'revoke'}"
        data = {"credential_digest": args.credential_digest} if action == "rotate" else {}
    try:
        status, result = asyncio.run(surface_request(wire.VERSION + path, data))
    except InternalServerUnavailable:
        print("surface: the local Controller is unavailable", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False), file=sys.stdout if status == 200 else sys.stderr)
    return int(status != 200)
