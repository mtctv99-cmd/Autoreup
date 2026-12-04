from __future__ import annotations

import asyncio
import logging

import pytest

from sever.adapters_download import DownloadAdapter, _YtdlpDiagnosticCapture


async def _run(monkeypatch, tmp_path, *, stderr=b"", stdout=b"", code=1):
    class Stream:
        def __init__(self, data):
            self.data = data

        async def read(self, size):
            # Split ERROR, ANSI sequences and secret values across reads too.
            result, self.data = self.data[:37], self.data[37:]
            return result

    class Process:
        returncode = None

        def __init__(self):
            self.stderr, self.stdout = Stream(stderr), Stream(stdout)

        async def wait(self):
            await asyncio.sleep(0)
            self.returncode = code
            return code

        def kill(self):
            raise AssertionError("A completed process must not be killed")

    async def spawn(*args, **kwargs):
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    adapter = DownloadAdapter()
    monkeypatch.setattr(adapter, "_download_tool_env", lambda: {})
    return await adapter._run_ytdlp_with_monitoring(
        ["yt-dlp", "--cookies", "/private/cookies.txt", "--add-headers",
         "Authorization: Bearer command-secret", "https://www.bilibili.com/video/BV123?token=url-secret"],
        str(tmp_path), 10, 10,
    )


@pytest.mark.asyncio
async def test_terminal_error_after_long_preamble_is_reported(monkeypatch, tmp_path, caplog):
    preamble = "[debug] yt-dlp version stable; Python; optional libraries; request handlers\n" * 3000
    stderr = preamble + "ERROR: [BiliBili] BV123: HTTP Error 412: Precondition Failed\n"
    # Reproduce why the old stderr_text[:300] diagnostic hid the actual cause.
    assert "412" not in stderr[:300]
    with caplog.at_level(logging.ERROR):
        assert await _run(monkeypatch, tmp_path, stderr=stderr.encode()) is None
    assert "method=yt-dlp provider=bilibili exit_code=1" in caplog.text
    assert "category=http http_status=412 evidence=ERROR: HTTP Error 412" in caplog.text
    assert "version stable" not in caplog.text
    assert len(caplog.text) < 600


@pytest.mark.asyncio
async def test_multiline_payload_credentials_and_paths_never_escape(monkeypatch, tmp_path, caplog):
    stderr = (
        "[debug] headers={'Authorization': 'Bearer debug-secret'}\n"
        "ERROR: HTTP Error 403: Login required "
        "https://user:password@example.com/video?token=query-secret#fragment "
        "Cookie: SESSDATA=cookie-secret; Authorization: Bearer auth-secret "
        "--cookies C:\\Users\\PrivateUser\\cookies.txt /home/private/.netrc\n"
        "  response body: {\"password\": \"body-secret\"}\n"
        "  X-Api-Key: header-secret\n"
        "Traceback: credentials in /private/cookie-store.txt\n"
    )
    with caplog.at_level(logging.ERROR):
        await _run(monkeypatch, tmp_path, stderr=stderr.encode())
    assert "category=login http_status=403" in caplog.text
    assert "Login or authentication required" in caplog.text
    for secret in ("debug-secret", "query-secret", "cookie-secret", "auth-secret", "body-secret",
                   "header-secret", "PrivateUser", "cookies.txt", ".netrc", "example.com",
                   "command-secret", "url-secret", "cookie-store"):
        assert secret not in caplog.text


@pytest.mark.parametrize(("message", "category", "status"), [
    ("HTTP Error 401: Unauthorized", "http", "401"),
    ("HTTP Error 403: Forbidden", "http", "403"),
    ("HTTP Error 404: Not Found", "http", "404"),
    ("HTTP Error 429: Too Many Requests", "rate_limit", "429"),
    ("HTTP Error 503: Service Unavailable", "http", "503"),
    ("This video requires VIP membership", "vip", None),
    ("Sign in to confirm your age", "login", None),
    ("This video is unavailable", "unavailable", None),
    ("This video has been removed", "unavailable", None),
    ("Unsupported URL: https://example.com/?token=secret", "unsupported", None),
    ("Unable to extract player response", "extractor", None),
    ("Connection reset by peer", "network", None),
    ("Temporary failure in name resolution", "network", None),
    ("The read operation timed out", "network", None),
    ("Unexpected response: secret-payload", "unknown", None),
])
def test_terminal_error_categories(message, category, status):
    capture = _YtdlpDiagnosticCapture()
    capture.feed(f"ERROR: {message}\n")
    result = capture.finish()
    assert f"category={category}" in result
    if status:
        assert f"http_status={status}" in result
    assert "secret" not in result


def test_bounded_capture_retains_last_error_across_newline_and_ansi_chunks():
    capture = _YtdlpDiagnosticCapture()
    capture.feed("ERROR: HTTP Error 403")
    capture.feed("\n")
    capture.feed("x" * 100_000)
    assert len(capture.pending) <= 8192
    capture.feed("\n\x1b[31mERR")
    capture.feed("OR: HTTP Error 429: Too Many Requests\x1b[0m")
    assert "category=rate_limit http_status=429" in capture.finish()


@pytest.mark.asyncio
@pytest.mark.parametrize("stderr", [b"", b"[debug] secret-payload\n", b"\xff\xfe\n"])
async def test_nonzero_without_terminal_error_is_explicit_unknown(monkeypatch, tmp_path, caplog, stderr):
    with caplog.at_level(logging.ERROR):
        assert await _run(monkeypatch, tmp_path, stderr=stderr, code=7) is None
    assert "exit_code=7 category=unknown" in caplog.text
    assert "No terminal ERROR line" in caplog.text
    assert "secret-payload" not in caplog.text


@pytest.mark.asyncio
async def test_stdout_terminal_error_is_safe_fallback(monkeypatch, tmp_path, caplog):
    with caplog.at_level(logging.ERROR):
        await _run(monkeypatch, tmp_path, stdout=b"ERROR: Unsupported URL: https://example.com/?token=secret\n")
    assert "category=unsupported" in caplog.text
    assert "example.com" not in caplog.text
    assert "secret" not in caplog.text


@pytest.mark.asyncio
async def test_success_still_returns_downloaded_file_without_error_log(monkeypatch, tmp_path, caplog):
    video = tmp_path / "video.mp4"
    video.write_bytes(b"video")
    assert await _run(monkeypatch, tmp_path, stdout=b"[download] 100% ETA 00:00\n", code=0) == str(video)
    assert "exit_code=" not in caplog.text


@pytest.mark.asyncio
async def test_process_error_does_not_log_command_or_raw_exception(monkeypatch, tmp_path, caplog):
    async def spawn(*args, **kwargs):
        raise OSError("Connection refused: https://user:password@example.com/?token=secret")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with caplog.at_level(logging.WARNING):
        assert await DownloadAdapter()._run_ytdlp_with_monitoring(
            ["yt-dlp", "--cookies", "/private/cookies.txt", "Authorization: Bearer command-secret"],
            str(tmp_path), 10, 10,
        ) is None
    assert "category=network" in caplog.text
    for secret in ("password", "example.com", "token", "command-secret", "cookies.txt"):
        assert secret not in caplog.text
