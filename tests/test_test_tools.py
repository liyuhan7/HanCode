from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from hancode.tooling.test_tools import run_tests
from hancode.tooling.registry import ToolResult


def test_run_tests_executes_configured_command_as_argv(tmp_path: Path) -> None:
    calls: list[dict[str, object]] = []

    def runner(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append({"args": args, **kwargs})
        return subprocess.CompletedProcess(args[0], 0, stdout="2 passed\n", stderr="")

    result = run_tests(tmp_path, "pytest -q", runner=runner)

    assert result == ToolResult(
        success=True,
        action_name="run_tests",
        exit_code=0,
        stdout="2 passed\n",
        stderr="",
        command="pytest -q",
    )
    assert len(calls) == 1
    call = calls[0]
    env = call.pop("env")
    assert isinstance(env, dict)
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert call == {
        "args": (["pytest", "-q"],),
        "cwd": tmp_path,
        "text": False,
        "capture_output": True,
        "check": False,
        "shell": False,
        "timeout": 120.0,
    }


def test_run_tests_reports_timeout_without_leaking_command_arguments(tmp_path: Path) -> None:
    def runner(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"], output="partial", stderr="late")

    result = run_tests(tmp_path, "pytest -q --token=secret-value", runner=runner)

    assert result == ToolResult(
        success=False,
        action_name="run_tests",
        error_summary="Test command timed out.",
        stdout="partial",
        stderr="late",
        timed_out=True,
        command="pytest -q --token=[REDACTED]",
    )


def test_run_tests_redacts_command_and_process_output(tmp_path: Path) -> None:
    def runner(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args[0],
            1,
            stdout="TOKEN=stdout-secret\n",
            stderr='{"api_key": "stderr-secret"}\n',
        )

    result = run_tests(
        tmp_path,
        "pytest -q --token=command-secret",
        runner=runner,
    )

    assert result.success is False
    assert result.command == "pytest -q --token=[REDACTED]"
    assert result.stdout == "TOKEN=[REDACTED]\n"
    assert result.stderr == '{"api_key": "[REDACTED]"}\n'
    assert "stdout-secret" not in str(result)
    assert "stderr-secret" not in str(result)


def test_run_tests_decodes_utf16_windows_launcher_failure(tmp_path: Path) -> None:
    message = "Bash/Service/CreateInstance/E_ACCESSDENIED\r\n"

    def runner(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(
            args[0],
            1,
            stdout=b"",
            stderr=message.encode("utf-16-le"),
        )

    result = run_tests(tmp_path, "bash tests.sh", runner=runner)

    assert result.stderr == message


def test_run_tests_persists_only_stable_os_error_metadata(tmp_path: Path) -> None:
    def runner(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        error = PermissionError(13, "secret path is denied")
        error.winerror = 5
        raise error

    result = run_tests(tmp_path, "python -m pytest", runner=runner)

    assert result.error_summary == (
        "Test command could not be started: PermissionError (errno=13, winerror=5)."
    )
    assert "secret path" not in str(result)


def test_run_tests_does_not_start_runner_without_a_configured_command(
    tmp_path: Path,
) -> None:
    calls: list[object] = []

    def runner(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args[0], 0)

    for command in (None, "", "   "):
        result = run_tests(tmp_path, command, runner=runner)
        assert result.success is False
        assert result.command is None

    assert calls == []


@pytest.mark.parametrize(
    "command",
    [
        "gcc hello.c && ./a.out",
        "pytest -q || echo failed",
        "pytest -q | tee report.txt",
        "pytest -q > report.txt",
        "pytest -q < input.txt",
        "pytest -q; echo done",
        "pytest -q $(Get-Content secret.txt)",
        "pytest -q `Get-Content secret.txt`",
    ],
)
def test_run_tests_rejects_shell_syntax_without_starting_runner(
    tmp_path: Path, command: str
) -> None:
    calls: list[object] = []

    def runner(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args[0], 0)

    result = run_tests(tmp_path, command, runner=runner)

    assert result.success is False
    assert result.error_summary == "Shell syntax is not supported for test commands."
    assert result.command is None
    assert calls == []


def test_run_tests_avoids_stale_python_bytecode_after_same_size_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    (tmp_path / "src").mkdir()
    module = tmp_path / "src" / "a.py"
    module.write_text("value = 1", encoding="utf-8")
    (tmp_path / "check.py").write_text(
        "from src.a import value\nassert value == 2\n", encoding="utf-8"
    )

    first = run_tests(tmp_path, "python check.py")
    assert first.success is False

    module.write_text("value = 2", encoding="utf-8")
    second = run_tests(tmp_path, "python check.py")

    assert second.success is True
    assert not (tmp_path / "src" / "__pycache__").exists()
