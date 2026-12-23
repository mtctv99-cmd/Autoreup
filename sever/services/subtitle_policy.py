"""Frozen destination policy for newly created jobs."""
from sever.workers.publish_bridge import get_upload_target

async def resolve_subtitle_policy_groups(redis, target_channels):
    groups = {}
    for channel in dict.fromkeys(target_channels or []):
        target = await get_upload_target(channel)
        if not target:
            raise ValueError(f"Unknown upload destination: {channel}")
        platform = str(target.get("platform") or "").lower()
        if platform not in {"youtube", "facebook", "tiktok"}:
            raise ValueError(f"Unsupported upload platform: {platform}")
        policy = "boxblur" if platform == "youtube" else "keep"
        groups.setdefault(policy, []).append(channel)
    return list(groups.items()) or [("keep", [])]

def policy_series_key(series_key, policy):
    return f"{series_key}:subtitle:{policy}" if series_key else ""
