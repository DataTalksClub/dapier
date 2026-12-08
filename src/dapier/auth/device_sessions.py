"""Legacy Dapier device sessions (``dapd_...``): resolve, rotate, revoke.

Human CLI sign-in now runs on the shared DTC issuer (oauth.dtcdev.click):
``dapier auth login`` uses the issuer's device grant through
DataTalksClub/auth ``dtc_device_login.issuer``, exactly like ``dataops
login``, and the agent API accepts the issuer's access tokens bound to
the Dapier resource. Dapier no longer mints pairings or runs its own
approval page.

Sessions issued before that switch keep working until they expire or are
replaced by a fresh ``dapier auth login``: ``resolve`` authenticates them as
the approving operator's DTC subject (the same subject an issuer token
carries, so grants and operator checks are unchanged), ``refresh`` rotates
one, ``revoke`` deletes one. Bearers are stored only as hashes.
"""

import base64
import hashlib
import os
import time

from ..clock import now_iso

PREFIX = "dapd_"
SESSION_TTL_SECONDS = 30 * 86400
# Grace window for the rotated-out token after a refresh, so a CLI that
# races itself (or two processes sharing a session file) is not locked out.
ROTATION_GRACE_SECONDS = 120


def table():
    import boto3

    return boto3.resource("dynamodb").Table(os.environ["DEVICE_SESSIONS_TABLE"])


def _hash(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def _secret():
    return PREFIX + base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode()


def _expired(item, now=None):
    now = now if now is not None else time.time()
    return int(item.get("ttl", 0)) <= now


def _session_item(subject, email):
    token = _secret()
    item = {
        "pk": f"session#{_hash(token)}",
        "kind": "session",
        "subject": str(subject),
        "email": str(email or ""),
        "created_at": now_iso(),
        "ttl": int(time.time()) + SESSION_TTL_SECONDS,
    }
    return token, item


def _put_session(store, subject, email):
    token, item = _session_item(subject, email)
    store.put_item(Item=item)
    return token, item["ttl"]


def create_session(subject, email, table_ref=None):
    """Mint a session directly (tests: stands in for a pre-switch session)."""
    return _put_session(table_ref or table(), subject, email)


def resolve(bearer, table_ref=None):
    """Session identity for a presented ``dapd_`` bearer, or None."""
    if not bearer or not bearer.startswith(PREFIX):
        return None
    item = (table_ref or table()).get_item(
        Key={"pk": f"session#{_hash(bearer)}"}
    ).get("Item")
    if not item or item.get("kind") != "session" or _expired(item):
        return None
    return {"subject": item["subject"], "email": item.get("email", "")}


def refresh(bearer, table_ref=None):
    """Rotate one session. Returns ``(new_token, expires_at)`` or None.

    The old item is claimed (rotated_at stamped, TTL cut to the grace
    window) before the replacement is minted, so a second refresh with the
    same token - a replay or a racing process - fails instead of forking a
    second live chain.
    """
    store = table_ref or table()
    if not bearer or not bearer.startswith(PREFIX):
        return None
    key = {"pk": f"session#{_hash(bearer)}"}
    old = store.get_item(Key=key).get("Item")
    if not old or old.get("kind") != "session" or _expired(old):
        return None
    try:
        store.update_item(
            Key=key,
            UpdateExpression="SET #t = :grace, #r = :now",
            ConditionExpression="attribute_exists(#pk) AND attribute_not_exists(#r)",
            ExpressionAttributeNames={"#pk": "pk", "#t": "ttl", "#r": "rotated_at"},
            ExpressionAttributeValues={
                ":grace": int(time.time()) + ROTATION_GRACE_SECONDS,
                ":now": now_iso(),
            },
        )
    except Exception:
        return None  # already rotated elsewhere
    return _put_session(store, old["subject"], old.get("email", ""))


def revoke(bearer, table_ref=None):
    """Delete one session. Returns True when a live session was removed."""
    if not bearer or not bearer.startswith(PREFIX):
        return False
    key = {"pk": f"session#{_hash(bearer)}"}
    store = table_ref or table()
    item = store.get_item(Key=key).get("Item")
    if not item or item.get("kind") != "session":
        return False
    store.delete_item(Key=key)
    return True
