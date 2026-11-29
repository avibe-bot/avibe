"""Health admission uses the represented account, not Session or Agent labels."""

from contextlib import contextmanager
from contextvars import ContextVar

from core.mobile_health_contract import MobileError
from vibe.authorization import AuthorizationContext, current_invocation_authority, instance_owner_context

HEALTH_AUTHORITY_REQUIRED = "health_owner_session_required"
HEALTH_AUTHORITY_MESSAGE = "Health commands are not available with this account on this instance."
HEALTH_AUTHORITY_NEXT = (
    "Tell the user plainly that Health on this Avibe is used from its owner's account. Do not suggest a workaround."
)


def _refused() -> MobileError:
    return MobileError(HEALTH_AUTHORITY_REQUIRED, 403)


def require_health_authority(context: AuthorizationContext | None) -> None:
    """Check the represented account and the installation it still speaks for, offline."""
    if context is None or not context.is_instance_owner:
        raise _refused()
    if not context.is_remote:
        return
    if not context.subject or not context.instance_id:
        raise _refused()
    try:
        from config.v2_config import V2Config
        from storage.remote_access_authorization_service import load_instance_binding_state
        from vibe.permissions import cached_instance_owner

        cloud = V2Config.load(persist_migrations=False).remote_access.vibe_cloud
        binding = load_instance_binding_state(ensure=False)
        if (cloud.runtime_credentials() is None or cloud.instance_id != context.instance_id or not binding
                or binding.get('state') != 'ready' or binding.get('instance_id') != context.instance_id
                or cloud.instance_kind not in ('personal', 'organization')
                or binding.get('instance_kind') != cloud.instance_kind):
            raise _refused()
        owner = cached_instance_owner(context.instance_id)
        if owner is not None:
            require_health_evidence(context, context.instance_id, owner.get('user_id'), owner.get('email'))
        from storage.mobile_store import check_retained_health_owner
        check_retained_health_owner(context)
    except Exception:
        # Only authority I/O lives in this boundary. Never turn unknown authority
        # into local administration, an availability diagnostic, or a traceback.
        raise _refused() from None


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

    if _ADMITTED.get() is context:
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


def require_health_evidence(context: AuthorizationContext, instance_id, subject, legacy_email=None) -> None:
    if not context.is_remote:
        return
    # An email in released, subjectless Health state may veto another account;
    # it never overrides an immutable subject or grants a role/binding by itself.
    matches = (subject == context.subject if subject is not None else
               bool(legacy_email and context.email and legacy_email.casefold() == context.email.casefold()))
    if instance_id != context.instance_id or not matches:
        raise _refused()


def require_health_subject(instance_id: str | None, subject: str | None, legacy_email=None) -> None:
    """Bind the account to the actual live result, cached producer or stored row."""
    require_health_evidence(health_command_context(), instance_id, subject, legacy_email)
