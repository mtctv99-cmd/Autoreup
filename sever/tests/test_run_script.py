from pathlib import Path


def _run_script_content() -> str:
    run_script = Path(__file__).resolve().parents[2] / "run.sh"
    return run_script.read_text()


def test_run_script_starts_backend_stack_mode() -> None:
    content = _run_script_content()

    assert "-m sever.runtime stack" in content
    assert "-m sever.runtime api" not in content


def test_run_script_bootstraps_backend_python_environment() -> None:
    content = _run_script_content()

    assert 'BACKEND_VENV_DIR="${BACKEND_VENV_DIR:-$ROOT_DIR/.venv}"' in content
    assert 'BACKEND_PYTHON="$BACKEND_VENV_DIR/bin/python"' in content
    assert 'python -m venv "$BACKEND_VENV_DIR"' in content
    assert '"$BACKEND_PYTHON" -m pip install' in content
    assert '"$BACKEND_PYTHON" -m sever.runtime stack' in content


def test_run_script_does_not_cleanup_jobs_by_default() -> None:
    content = _run_script_content()

    assert 'SEVER_RUN_CLEANUP:-false' in content
    assert 'SEVER_SKIP_CLEANUP:-true' in content


def test_run_script_backend_environment_includes_stt_and_api_dependencies() -> None:
    content = _run_script_content()

    for dependency in [
        "fastapi",
        "uvicorn",
        "redis",
        "pydantic",
        "requests",
        "httpx",
        "aiohttp",
        "pydub",
        "deep-translator",
        "torch",
        "torchaudio",
        "funasr",
        "psutil",
        "cryptography",
        "DrissionPage",
        "edge-tts",
        "gTTS",
        "websocket-client",
    ]:
        assert dependency in content
