"""CLI sign-in plumbing on the agent API: the public config the CLI reads,
and the legacy device-session refresh/revoke.

Human sign-in runs on the shared DTC issuer (oauth.dtcdev.click), the same
path as ``dataops login``: ``dapier auth login`` drives the issuer's RFC 8628
device grant through DataTalksClub/auth ``dtc_device_login.issuer`` for this
API's resource, the person approves on ``https://oauth.dtcdev.click/device``
(Google SSO, verified @datatalks.club accounts only, the issuer's concrete
error pages), and the agent API accepts the resulting access token
(``common.authenticate``). Dapier runs no pairing page or pairing endpoints
of its own; the old pairing routes answer 410 with directions.

Device sessions (``dapd_…``) issued before the switch keep working until
they expire or a fresh login replaces them: ``device_refresh`` rotates one,
``device_revoke`` deletes one (``dapier auth logout``).
"""

from ...auth import device_sessions
from ...auth.dtc_auth import auth_config, issuer_config
from .common import _bearer, _json_response, _no_store

__all__ = ["device_pairing_moved", "device_refresh", "device_revoke", "public_config"]

MOVED_MESSAGE = (
    "Dapier sign-in moved to the shared DTC issuer (oauth.dtcdev.click). "
    "Update the dapier CLI and run `dapier auth login` again."
)


def public_config():
    """Where the CLI signs in: the shared issuer and this API's resource."""
    issuer = issuer_config()
    cognito = auth_config()
    return _json_response(200, {
        "sign_in": "shared-issuer",
        "issuer_url": issuer["issuer"],
        "resource": issuer["resource"],
        "cli_client_id": "dtc-cli",
        "device_login": True,
        # The browser console still signs in through the Cognito layer.
        "auth_base_url": cognito["base_url"],
    })


def device_pairing_moved(_event):
    """The retired Dapier pairing routes (start/token/pending/approve)."""
    return _no_store(_json_response(410, {
        "error": "sign_in_moved",
        "error_description": MOVED_MESSAGE,
        "issuer_url": issuer_config()["issuer"],
    }))


def device_refresh(event):
    """Rotate the caller's legacy device session; returns the replacement token."""
    token = _bearer(event)
    rotated = device_sessions.refresh(token) if token.startswith(device_sessions.PREFIX) else None
    if not rotated:
        return _no_store(_json_response(401, {"error": "Invalid Dapier device session"}))
    new_token, expires_at = rotated
    return _no_store(_json_response(200, {
        "token": new_token, "expires_at": expires_at,
    }))


def device_revoke(event):
    """Revoke the caller's legacy device session (dapier auth logout)."""
    token = _bearer(event)
    revoked = device_sessions.revoke(token) if token.startswith(device_sessions.PREFIX) else False
    return _no_store(_json_response(200, {"revoked": bool(revoked)}))
