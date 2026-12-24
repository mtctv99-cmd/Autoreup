#!/usr/bin/env python3
"""Production Bilibili scanner for Autoreup V2 discovery_worker.

Contract: prints JSON {"next_cursor_token": "...", "episodes": [...]} to stdout.
Uses the legacy Bilibili account cookie from config/bilibili_cookie (JSON, mode 600)
when present; never prints cookie values.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
BV_RE = re.compile(r"BV[0-9A-Za-z]{10}")


def load_cookie_header() -> str:
    path = Path(
        os.environ.get("BILIBILI_COOKIE_FILE")
        or Path(__file__).resolve().parents[1] / "config" / "bilibili_cookie"
    )
    if not path.is_file():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    keys = ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid")
    return "; ".join(f"{k}={data[k]}" for k in keys if data.get(k))


def fetch_json(url: str, cookie: str, retries: int = 1) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Referer": "https://www.bilibili.com/",
            "Accept": "application/json,text/plain,*/*",
            **({"Cookie": cookie} if cookie else {}),
        },
    )
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
            if not isinstance(payload, dict):
                raise RuntimeError("Bilibili API returned non-object JSON")
            return payload
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code == 429 and attempt < retries:
                time.sleep(2 + attempt * 2)
                continue
            raise RuntimeError(f"Bilibili API HTTP {exc.code}") from exc
        except Exception as exc:
            last = exc
            if attempt < retries:
                time.sleep(1)
                continue
            raise RuntimeError(f"Bilibili API request failed: {type(exc).__name__}") from exc
    raise RuntimeError(f"Bilibili API request failed: {type(last).__name__}")


def resolve_short_url(url: str) -> str:
    if "b23.tv" not in urllib.parse.urlparse(url).netloc.lower():
        return url
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.geturl() or url
    except Exception:
        return url


def episode(
    external_id: str,
    episode_number: int | None,
    title: str,
    url: str,
    *,
    duration: int | None = None,
    bvid: str = "",
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "external_episode_id": external_id,
        "episode_number": episode_number,
        "title": title,
        "episode_url": url,
        "subtitle_policy": "keep",
    }
    if duration:
        out["duration"] = duration
        out["duration_ms"] = duration * 1000
    if bvid:
        out["bvid"] = bvid
    return out


def scan_space_list(url: str, cookie: str) -> list[dict[str, Any]]:
    parsed = urllib.parse.urlparse(url)
    mid_match = re.search(r"space\.bilibili\.com/(?:[a-z]{2}/)?(\d+)", url)
    sids = re.findall(r"(?:^|/)(\d+)$", parsed.path.rstrip("/"))
    sid_match = re.search(r"(?:[?&]sid=|/lists/|/series/)(\d+)", url)
    mid = mid_match.group(1) if mid_match else ""
    sid = sid_match.group(1) if sid_match else (sids[-1] if sids else "")
    if not mid or not sid:
        return []
    endpoints = (
        ("https://api.bilibili.com/x/polymer/web-space/seasons_archives_list", "season_id"),
        ("https://api.bilibili.com/x/polymer/web-space/series_archives_list", "series_id"),
    )
    for endpoint, sid_key in endpoints:
        videos: list[dict[str, Any]] = []
        page_num = 1
        while page_num <= 50:
            params = urllib.parse.urlencode(
                {
                    "mid": mid,
                    sid_key: sid,
                    "page_num": str(page_num),
                    "page_size": "30",
                    "sort_reverse": "false",
                }
            )
            try:
                payload = fetch_json(f"{endpoint}?{params}", cookie)
            except RuntimeError as exc:
                if "HTTP 404" in str(exc):
                    break
                raise
            if payload.get("code") != 0:
                break
            data = payload.get("data") or {}
            archives = data.get("archives")
            if not isinstance(archives, list):
                break
            for arc in archives:
                bvid = str(arc.get("bvid") or "")
                if not bvid:
                    continue
                videos.append(
                    episode(
                        bvid,
                        len(videos) + 1,
                        str(arc.get("title") or ""),
                        f"https://www.bilibili.com/video/{bvid}",
                        duration=int(arc.get("duration") or 0) or None,
                        bvid=bvid,
                    )
                )
            total = int((data.get("page") or {}).get("total") or 0)
            if not archives or (total and len(videos) >= total) or len(archives) < 30:
                break
            page_num += 1
        if videos:
            return videos
    return []


def scan_video(url: str, cookie: str) -> list[dict[str, Any]]:
    match = BV_RE.search(url)
    if not match:
        return []
    bvid = match.group(0)
    payload = fetch_json(
        f"https://api.bilibili.com/x/web-interface/view?bvid={urllib.parse.quote(bvid)}",
        cookie,
    )
    code = int(payload.get("code") or 0)
    if code != 0:
        if code in (-404, 62002, 62004):
            return []
        raise RuntimeError(f"Bilibili view API code {code}")
    data = payload.get("data") or {}
    main_title = str(data.get("title") or "")
    ugc_season = data.get("ugc_season") or {}
    sections = ugc_season.get("sections") if isinstance(ugc_season, dict) else None
    if sections:
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for section in sections:
            for ep in section.get("episodes") or []:
                ep_bvid = str(ep.get("bvid") or "")
                if not ep_bvid or ep_bvid in seen:
                    continue
                seen.add(ep_bvid)
                arc = ep.get("arc") or {}
                page = ep.get("page") or {}
                title = str(ep.get("title") or arc.get("title") or main_title)
                out.append(
                    episode(
                        ep_bvid,
                        len(out) + 1,
                        title,
                        f"https://www.bilibili.com/video/{ep_bvid}",
                        duration=int(page.get("duration") or arc.get("duration") or 0) or None,
                        bvid=ep_bvid,
                    )
                )
        if out:
            return out
    pages = data.get("pages") or []
    if len(pages) > 1:
        out = []
        for page in pages:
            p_num = int(page.get("page") or len(out) + 1)
            identity = f"{bvid}?p={p_num}" if p_num > 1 else bvid
            out.append(
                episode(
                    identity,
                    p_num,
                    str(page.get("part") or f"P{p_num}"),
                    f"https://www.bilibili.com/video/{bvid}?p={p_num}",
                    duration=int(page.get("duration") or 0) or None,
                    bvid=bvid,
                )
            )
        return out
    if pages or data.get("bvid"):
        return [
            episode(
                bvid,
                1,
                main_title,
                f"https://www.bilibili.com/video/{bvid}",
                duration=int((pages[0] if pages else {}).get("duration") or data.get("duration") or 0)
                or None,
                bvid=bvid,
            )
        ]
    return []


def scan(url: str, cookie: str) -> list[dict[str, Any]]:
    url = resolve_short_url(url.strip())
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()
    if "space.bilibili.com" in host:
        return scan_space_list(url, cookie)
    if "bilibili.com" in host or "b23.tv" in host:
        return scan_video(url, cookie)
    raise RuntimeError("unsupported source host")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-id", required=True)
    parser.add_argument("--source-type", default="")
    parser.add_argument("--url", required=True)
    parser.add_argument("--anchor", default="")
    parser.add_argument("--cursor", default="")
    args = parser.parse_args()
    cookie = load_cookie_header()
    try:
        episodes = scan(args.url, cookie)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(
        json.dumps(
            {"next_cursor_token": args.cursor or "", "episodes": episodes},
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
