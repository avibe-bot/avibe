"""Health admission uses the represented account, not Session or Agent labels."""

from core.mobile_health_contract import MobileError
from vibe.authorization import AuthorizationContext, current_invocation_authority, instance_owner_context

HEALTH_AUTHORITY_REQUIRED = "health_owner_session_required"
HEALTH_AUTHORITY_MESSAGE = "Health commands are not available with this account on this instance."
HEALTH_AUTHORITY_NEXT = (
    "Tell the user plainly that Health on this Avibe is used from its owner's account. Do not suggest a workaround."
)


def require_health_authority(context: AuthorizationContext | None) -> None:
    """Check an already resolved principal. Missing HTTP authority is not local Owner."""
    if (context is None or not context.is_instance_owner
            or (context.is_remote and not (context.subject and context.instance_id))):
        raise MobileError(HEALTH_AUTHORITY_REQUIRED, 403)


def require_health_command_authority() -> None:
    """Apply the CLI's represented authority; unrepresented commands retain local access."""
    context = current_invocation_authority()
    if context is None:
        # Store entry points can also be called without main() installing a context.
        # A declared remote caller must not become local just because it took that path.
        from core.caller_context import env_declares_remote_caller

        if env_declares_remote_caller():
            from vibe.cli import _cli_invocation_authority

            require_health_authority(_cli_invocation_authority())
            return
        context = instance_owner_context()
    require_health_authority(context)
