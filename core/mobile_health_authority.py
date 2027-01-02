"""Health admission checks that an invocation belongs to this installation.

Any recognized account may stop or clear its own Health. Reading, and connecting
one's own, require a member or owner. Standalone local execution
(``instance_owner_context()``) acts as the owner. Refused: a context with no or an
unknown role (remote or not), a declared remote caller without valid claims,
or one whose claims name another instance, binding or instance kind than this
installation's current ready binding. Session or Agent labels never count.
"""

from contextlib import contextmanager
from contextvars import ContextVar

from core.mobile_health_contract import MobileError
from vibe.authorization import (
    INSTANCE_ROLES, AuthorizationContext, current_invocation_authority, instance_owner_context,
)

HEALTH_AUTHORITY_REQUIRED = "health_sign_in_required"
HEALTH_AUTHORITY_MESSAGE = "Sign in to this Avibe again to use Health."
HEALTH_AUTHORITY_NEXT = "Health was not used. Tell the user to sign in to this Avibe again to use Health."


def _refused() -> MobileError:
    return MobileError(HEALTH_AUTHORITY_REQUIRED, 403)


def require_health_authority(context: AuthorizationContext | None) -> None:
    """Check, offline, that the represented account speaks for this installation."""
    if context is None or context.instance_role not in INSTANCE_ROLES:
        # An account carries a recognized role. A blank context is what an
        # untrusted caller resolves to, not standalone local execution.
        raise _refused()
    if not context.is_remote:
        return
    if not context.subject or not context.instance_id:
        raise _refused()
    try:
        from config.v2_config import V2Config
        from storage.remote_access_authorization_service import load_instance_binding_state

        cloud = V2Config.load(persist_migrations=False).remote_access.vibe_cloud
        binding = load_instance_binding_state(ensure=False)
        if (cloud.runtime_credentials() is None or cloud.instance_id != context.instance_id or not binding
                or binding.get('state') != 'ready' or binding.get('instance_id') != context.instance_id
                or cloud.instance_kind not in ('personal', 'organization')
                or binding.get('instance_kind') != cloud.instance_kind
                or (context.instance_kind is not None and context.instance_kind != cloud.instance_kind)):
            raise _refused()
    except Exception:
        # Only authority I/O lives in this boundary. Never turn unknown authority
        # into local administration, an availability diagnostic, or a traceback.
        raise _refused() from None


HEALTH_CONNECT_MEMBERS_ONLY = 'health_connect_members_only'


def require_health_member(context: AuthorizationContext | None) -> None:
    """Who may connect his own Health: everybody who can chat here, after ``require_health_authority``."""
    if context is None or not context.can_chat:
        raise MobileError(HEALTH_CONNECT_MEMBERS_ONLY, 403)


def resolve_health_command_context() -> AuthorizationContext:
    """Resolve the outer CLI invocation, before argument errors or private operations."""
    from core.caller_context import env_declares_remote_caller

    if not env_declares_remote_caller():
        return instance_owner_context()
    from vibe.cli import _cli_invocation_authority

    try:
        context = _cli_invocation_authority()
    except Exception:
        raise _refused() from None
    if context is None:
        raise _refused()
    return context


def health_command_context() -> AuthorizationContext:
    return current_invocation_authority() or resolve_health_command_context()


_ADMITTED = ContextVar('health_command_admission', default=None)


@contextmanager
def admitted_health_command(context: AuthorizationContext):
    from vibe.authorization import invocation_authority

    if context is not None and _ADMITTED.get() is context:
        yield
        return
    require_health_authority(context)
    token = _ADMITTED.set(context)
    try:
        with invocation_authority(context):
            yield
    finally:
        _ADMITTED.reset(token)


def require_health_command_authority() -> None:
    context = health_command_context()
    if _ADMITTED.get() is not context:
        require_health_authority(context)
