"""Worker transport restricted to loopback, without proxies or redirects."""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any

from .client import ControlPlaneClient, ControlPlaneError, LeaseConflictError

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _LoopbackClient(ControlPlaneClient):
    def __init__(self, base_url: str, *, auth_token: str | None = None) -> None:
        match = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})/?", base_url)
        if match is None or not 1 <= int(match[1]) <= 65535:
            raise ValueError("API URL must be http://127.0.0.1:PORT")
        super().__init__(f"http://127.0.0.1:{int(match[1])}", auth_token=auth_token)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def _post_json(self, path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        # ponytail: keep loopback-only transport here until SDK accepts a custom opener.
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.auth_token:
            headers["Authorization"] = f"Bearer {self.auth_token}"
        request = urllib.request.Request(self.base_url + path, json.dumps(payload).encode(), headers, method="POST")
        try:
            with self._opener.open(request, timeout=self.timeout_secs) as response:
                raw = response.read(262145)
                if len(raw) > 262144:
                    raise ControlPlaneError(response.status, "oversized API response")
                return response.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            with exc:
                raw = exc.read(4096).decode(errors="replace")
            try:
                detail = json.loads(raw).get("error", raw)
            except (ValueError, AttributeError):
                detail = raw
            error = LeaseConflictError if exc.code == 409 else ControlPlaneError
            raise error(exc.code, detail or exc.reason) from None
