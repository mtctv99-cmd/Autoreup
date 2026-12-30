"""Server-side YouTube OAuth credentials for upload workers.

The refresh token is stored encrypted by ``sever.api.routes.youtube_oauth``;
this module is the read side so the queue never imports FastAPI.
"""
from __future__ import annotations

import base64
import hashlib
import logging
from dataclasses import dataclass

from cryptography.fernet import Fernet, InvalidToken

from sever.config.static import get_youtube_oauth_config
from sever.data.db import get_db

logger = logging.getLogger(__name__)


class OAuthConfigError(RuntimeError):
    """Encryption key or client credentials are missing/invalid on this server."""


@dataclass(frozen=True)
class ChannelToken:
    profile_id: str
    channel_id: str
    refresh_token: str


def _fernet() -> Fernet:
    key = str(get_youtube_oauth_config().get("encryption_key") or "")
    if len(key) < 32:
        raise OAuthConfigError("YouTube OAuth encryption key is not configured")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()))


def client_credentials() -> tuple[str, str]:
    config = get_youtube_oauth_config()
    client_id = str(config.get("client_id") or "")
    client_secret = str(config.get("client_secret") or "")
    if not client_id or not client_secret:
        raise OAuthConfigError("YouTube OAuth client credentials are not configured")
    return client_id, client_secret


def _lookup(profile_id: str, channel_ucid: str) -> tuple[str, str, str] | None:
    """Return (profile_id, channel_id, encrypted) by profile, else by channel.

    Two queue profiles can point at the same YouTube channel; one consent must
    serve both, so the channel fallback keeps a spare/rotation token usable.
    """
    with get_db() as conn:
        if profile_id:
            row = conn.execute(
                "SELECT profile_id, channel_id, refresh_token FROM youtube_oauth_tokens WHERE profile_id = ?",
                (profile_id,),
            ).fetchone()
            if row is not None:
                return str(row["profile_id"]), str(row["channel_id"]), str(row["refresh_token"])
        if channel_ucid:
            row = conn.execute(
                "SELECT profile_id, channel_id, refresh_token FROM youtube_oauth_tokens WHERE channel_id = ?",
                (channel_ucid,),
            ).fetchone()
            if row is not None:
                return str(row["profile_id"]), str(row["channel_id"]), str(row["refresh_token"])
    return None


def has_token(profile_id: str, channel_ucid: str = "") -> bool:
    """Cheap connectivity check used before claiming queue work."""
    if not profile_id and not channel_ucid:
        return False
    try:
        return _lookup(profile_id, channel_ucid) is not None
    except Exception:
        logger.debug("youtube oauth: token lookup failed for %s", profile_id, exc_info=True)
        return False


def load_token(profile_id: str, channel_ucid: str = "") -> ChannelToken | None:
    """Return the decrypted token for a profile (or its channel), or None."""
    if not profile_id and not channel_ucid:
        return None
    row = _lookup(profile_id, channel_ucid)
    if row is None:
        return None
    owner_profile, channel_id, encrypted = row
    try:
        secret = _fernet().decrypt(encrypted.encode()).decode()
    except (InvalidToken, OAuthConfigError, ValueError):
        logger.warning("youtube oauth: stored token for %s cannot be decrypted", owner_profile)
        return None
    return ChannelToken(profile_id=owner_profile, channel_id=channel_id, refresh_token=secret)


def upload_token_ready(profile_id: str, channel_ucid: str = "") -> bool:
    """Check uploader credentials locally without refreshing or contacting Google."""
    try:
        if not all(value.strip() for value in client_credentials()):
            return False
        expected = channel_ucid.strip()
        token = load_token(profile_id.strip(), expected)
        return bool(token and token.refresh_token.strip() and token.channel_id.strip()
                    and (not expected or token.channel_id.strip() == expected))
    except Exception:
        # A missing database/table or bad config must leave the job unclaimed.
        return False
