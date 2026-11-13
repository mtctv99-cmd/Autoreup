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


def has_token(profile_id: str) -> bool:
    """Cheap connectivity check used before claiming queue work."""
    if not profile_id:
        return False
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT 1 FROM youtube_oauth_tokens WHERE profile_id = ?", (profile_id,)
            ).fetchone()
    except Exception:
        logger.debug("youtube oauth: token lookup failed for %s", profile_id, exc_info=True)
        return False
    return row is not None


def load_token(profile_id: str) -> ChannelToken | None:
    """Return the decrypted token for a profile, or None when not connected."""
    if not profile_id:
        return None
    with get_db() as conn:
        row = conn.execute(
            "SELECT channel_id, refresh_token FROM youtube_oauth_tokens WHERE profile_id = ?",
            (profile_id,),
        ).fetchone()
    if row is None:
        return None
    try:
        secret = _fernet().decrypt(str(row["refresh_token"]).encode()).decode()
    except (InvalidToken, OAuthConfigError, ValueError):
        logger.warning("youtube oauth: stored token for %s cannot be decrypted", profile_id)
        return None
    return ChannelToken(profile_id=profile_id, channel_id=str(row["channel_id"]), refresh_token=secret)
