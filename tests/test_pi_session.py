"""Run the installed Pi SDK against a local, scripted OpenAI-compatible endpoint."""

import asyncio
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hancode.core.state import load_state
from hancode.interfaces.cli import app
from hancode.storage.workspace import init_project_workspace


def project(root: Path, **changes: object) -> None:
    init_project_workspace(root, "sample", "Course", "Calculator")
    (root / "src").mkdir()
    (root / "src/add.py").write_text("answer = 0\n")
    (root / "assignment.md").write_text("do not edit")
    (root / "check.py").write_text("from src.add import answer\nassert answer == 2\n")
    path = root / ".hancode/project.json"
    data = json.loads(path.read_text())
    data.update(test_command="python check.py", protected_patterns=["assignment.md"])
    data.update(changes)
    path.write_text(json.dumps(data))


def test_pi_command_is_available() -> None:
    result = CliRunner().invoke(app, ["code", "--help"])
    assert result.exit_code == 0, result.output


@pytest.mark.skipif(os.getenv("HANCODE_PI_TEST") != "1", reason="Requires installed Pi SDK")
@pytest.mark.parametrize("mode", ["cli", "tui"])
def test_pi_conversation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    def edit(before: int, after: int) -> tuple[str, dict[str, str]]:
        return "edit_file", {
            "path": "src/add.py",
            "old_string": f"answer = {before}",
            "new_string": f"answer = {after}",
            "reason": "correct the sum",
        }

    script = [
        [("read_file", {"path": "src/add.py"}), ("list_files", {})],
        [("write_file", {"path": "assignment.md", "content": "bad", "reason": "change"})],
        [edit(0, 1), ("run_tests", {})],
        [edit(1, 2), ("run_tests", {})],
        "fixed successfully",
        "same session",
    ]
    requests = []
    auth_ok = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(req)
            auth_ok.append(self.headers.get("Authorization") == "Bearer dummy-local-only")
            reply = script.pop(0) if script else "extra request"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if isinstance(reply, str):
                delta = {"content": reply}
                finish = "stop"
            else:
                delta = {
                    "tool_calls": [
                        {
                            "index": i,
                            "id": f"call_{len(requests)}_{i}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                        for i, (name, args) in enumerate(reply)
                    ]
                }
                finish = "tool_calls"
            for part, reason in [({"role": "assistant", **delta}, None), ({}, finish)]:
                chunk = {
                    "id": "resp",
                    "object": "chat.completion.chunk",
                    "model": "sample",
                    "choices": [{"index": 0, "delta": part, "finish_reason": reason}],
                }
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        project(
            tmp_path,
            llm_provider="openai_compatible",
            model_name="sample",
            credential_source="env",
            provider_max_retries=0,
            provider_base_url=f"http://127.0.0.1:{server.server_port}/v1",
        )
        monkeypatch.setenv("OPENAI_API_KEY", "dummy-local-only")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            if mode == "cli":
                result = CliRunner().invoke(
                    app,
                    ["code", "--project-root", str(tmp_path)],
                    input="fix the sum\ny\n/report\n/diff\nexplain it\n/exit\n",
                )
                assert result.exit_code == 0, (result.output, result.exception)
                assert "fixed successfully" in result.output and "same session" in result.output
                assert (tmp_path / ".hancode/tasks/task-001/DELIVERABLES.md").is_file()
                assert "TEST_REPORT.md" in result.output and "+answer = 2" in result.output
            else:
                asyncio.run(exercise_tui(tmp_path))
        finally:
            server.shutdown()
            thread.join()
    assert len(requests) == 6
    assert all(auth_ok)
    assert "fixed successfully" in str(requests[-1]["messages"])
    assert "assignment.md" in str(requests[2]["messages"])
    assert "AssertionError" in str(requests[3]["messages"])
    assert "bash" not in {x["function"]["name"] for x in requests[0]["tools"]}
    assert (tmp_path / "assignment.md").read_text() == "do not edit"
    assert (tmp_path / "src/add.py").read_text() == "answer = 2\n"
    task = tmp_path / ".hancode/tasks/task-001"
    state = load_state(task)
    assert state.checkpoint_seq == 2
    assert state.latest_test_status == "passed"
    assert state.files_changed == ("src/add.py",)
    assert "dummy-local-only" not in (task / "trace.jsonl").read_text()
    assert (task / "TEST_REPORT.md").exists()
    assert (task / "IMPLEMENTATION.md").exists()
    assert "assignment.md" not in (task / "PLAN.md").read_text(encoding="utf-8")
    assert "src/add.py" in (task / "PLAN.md").read_text(encoding="utf-8")
    report = CliRunner().invoke(
        app,
        [
            "export",
            "--task",
            "task-001",
            "--profile",
            "learning",
            "--project-root",
            str(tmp_path),
            "--out",
            str(tmp_path / "pack"),
        ],
    )
    assert report.exit_code == 0, report.output
    assert (tmp_path / "pack/IMPLEMENTATION.md").is_file()
    assert (tmp_path / "pack/TEST_REPORT.md").is_file()


async def exercise_tui(root: Path) -> None:
    from hancode.interfaces.tui.app import HanCodeTuiApp
    from hancode.interfaces.tui.widgets.activity_feed import ActivityFeed
    from hancode.interfaces.tui.dialogs import CodeApprovalDialog

    ui = HanCodeTuiApp(project_root=root)
    async with ui.run_test(size=(120, 38)) as pilot:
        await pilot.pause()
        for index, goal in enumerate(("fix the sum", "explain it"), 1):
            ui.submit_input(goal)
            for _ in range(300):
                await pilot.pause(0.05)
                if isinstance(ui.screen, CodeApprovalDialog):
                    await pilot.press("y")
                if not ui.controller.state.busy:
                    break
            assert ui.controller.state.last_error is None
            assert not ui.controller.state.busy
            assert ui.controller.state.active_task_id == f"task-{index:03}"
            feed = ui.screen.query_one("#tui-activity-feed", ActivityFeed)
            assert ("fixed successfully" if index == 1 else "same session") in "".join(
                line.text for line in feed.lines
            )
