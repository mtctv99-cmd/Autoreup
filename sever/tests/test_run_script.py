from pathlib import Path


def test_run_script_starts_backend_stack_mode() -> None:
    run_script = Path(__file__).resolve().parents[2] / "run.sh"

    content = run_script.read_text()

    assert "python -m sever.runtime stack" in content
    assert "python -m sever.runtime api" not in content
