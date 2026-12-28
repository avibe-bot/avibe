"""Live account-service authority for one registered browser link."""

from __future__ import annotations

from contextlib import nullcontext
from typing import Callable

from config.v2_config import V2Config
from core.mobile_health_contract import MobileError, text
from vibe.authorization import AuthorizationContext, context_from_session_payload

_LINK_SOURCES = ("owner", "email", "email_domain", "organization_group")


def check_browser_account(
    config: V2Config, *, subject: str, account_session_id: str, binding_id: str,
    before_send: Callable[[], None] | None = None,
) -> AuthorizationContext:
    from vibe.remote_access import (
        BackendRequestError, OAuthCodeExchangeError, _device_json_request, session_claims_from_oidc,
    )

    from vibe.browser_account_transport import recheck_before_send

    try:
        with recheck_before_send(before_send) if before_send is not None else nullcontext():
            response = _device_json_request(
                config,
                "POST",
                "browser-link/authorization",
                {"sub": subject, "account_session_id": account_session_id, "binding_id": binding_id},
                timeout=5.0,
            )
    except BackendRequestError as error:
        if error.status == 403 and error.payload.get("error") == "access_denied":
            raise MobileError("invalid_link", 403) from None
        raise MobileError("authorization_unavailable", 503) from None
    except (ValueError, RuntimeError, OSError):
        raise MobileError("authorization_unavailable", 503) from None

    cloud = config.remote_access.vibe_cloud
    kind = response.get("instance_kind")
    revision = response.get("vibe_authorization_revision")
    if (
        response.get("sub") != subject
        or response.get("account_session_id") != account_session_id
        or response.get("binding_id") != binding_id
        or response.get("vibe_instance_id") != cloud.instance_id
        or kind not in ("personal", "organization")
        or kind != cloud.instance_kind
        or response.get("vibe_instance_access_source") not in _LINK_SOURCES
        or type(revision) is not int
        or revision < 0
    ):
        raise MobileError("authorization_unavailable", 503)
    try:
        email = text(response.get("email"), limit=320)
        # The browser-link endpoint uses its own revision field. Project it
        # onto the existing validated account claims without issuing an SID.
        claims = session_claims_from_oidc(config, {
            **response, "vibe_instance_authorization_revision": revision,
        })
    except (ValueError, OAuthCodeExchangeError, MobileError):
        raise MobileError("authorization_unavailable", 503) from None
    return context_from_session_payload({**claims, "sub": subject, "email": email, "vibe_instance_kind": kind})
