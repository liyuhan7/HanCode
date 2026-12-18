"""Task description file import: task create --description-file + context section."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hancode.app.task_service import TaskService
from hancode.core.errors import HanCodeError
from hancode.core.models import Phase
from hancode.core.state import load_state
from hancode.interfaces import cli
from hancode.runtime.context import build_context
from hancode.core.config import load_config
from hancode.storage.workspace import init_project_workspace, init_task_workspace


runner = CliRunner()


def _make_project(tmp_path: Path) -> Path:
    project_root = tmp_path / "project"
    project_root.mkdir()
    init_project_workspace(project_root, "course-project", "AI4SE", "Harness")
    return project_root


def _task_root(project_root: Path) -> Path:
    return project_root / ".hancode" / "tasks" / "task-001"


# =========================================================================
# TaskService.create imports the description file
# =========================================================================


def test_task_create_copies_description_file_into_task_workspace(tmp_path: Path) -> None:
    project_root = _make_project(tmp_path)
    description = tmp_path / "实验需求.md"
    description.write_text("# 实验需求\n\n实现一个 HTML 导航器。\n", encoding="utf-8")

    service = TaskService()
    service.create(
        project_root,
        "Implement the navigator",
        task_id="task-001",
        description_file=description,
    )

    task_root = _task_root(project_root)
    imported = task_root / "TASK_DESCRIPTION.md"
    assert imported.is_file()
    assert imported.read_text(encoding="utf-8") == "# 实验需求\n\n实现一个 HTML 导航器。\n"

    state = load_state(task_root)
    assert state.goal == "Implement the navigator"


def test_task_create_without_description_file_keeps_legacy_behavior(tmp_path: Path) -> None:
    project_root = _make_project(tmp_path)

    service = TaskService()
    service.create(project_root, "Implement login", task_id="task-001")

    task_root = _task_root(project_root)
    assert not (task_root / "TASK_DESCRIPTION.md").exists()
    assert load_state(task_root).goal == "Implement login"


def test_task_create_rejects_missing_description_file(tmp_path: Path) -> None:
    project_root = _make_project(tmp_path)

    service = TaskService()
    with pytest.raises(HanCodeError) as excinfo:
        service.create(
            project_root,
            "Implement login",
            task_id="task-001",
            description_file=tmp_path / "no-such-file.md",
        )

    structured = excinfo.value.to_dict()
    assert structured["error_code"] == "task_description_file_unreadable"
    assert structured["suggested_fix"]


# =========================================================================
# CLI task create --description-file
# =========================================================================


def test_cli_task_create_with_description_file_imports_it(
    tmp_path: Path,
) -> None:
    project_root = _make_project(tmp_path)
    description = tmp_path / "实验需求.md"
    description.write_text("# 实验需求\n\n实现一个 HTML 导航器。\n", encoding="utf-8")

    result = runner.invoke(
        cli.app,
        [
            "task",
            "create",
            "Implement the navigator",
            "--task-id",
            "task-001",
            "--description-file",
            str(description),
            "--project-root",
            str(project_root),
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["command"] == "task create"
    assert payload["status"] == "completed"
    task_root = _task_root(project_root)
    assert (task_root / "TASK_DESCRIPTION.md").is_file()


def test_cli_task_create_rejects_unreadable_description_file(
    tmp_path: Path,
) -> None:
    project_root = _make_project(tmp_path)

    result = runner.invoke(
        cli.app,
        [
            "task",
            "create",
            "Implement login",
            "--description-file",
            str(tmp_path / "no-such-file.md"),
            "--project-root",
            str(project_root),
        ],
    )

    assert result.exit_code != 0
    payload = json.loads(result.stdout)
    assert payload["error"]["error_code"] == "task_description_file_unreadable"


# =========================================================================
# ContextBuilder reads the imported description in spec/plan phases
# =========================================================================


def test_spec_context_includes_imported_task_description(tmp_path: Path) -> None:
    project_root = _make_project(tmp_path)
    task_root = init_task_workspace(
        project_root, "task-001", goal="Implement the navigator."
    )
    (task_root / "TASK_DESCRIPTION.md").write_text(
        "# 实验需求\n\nAPI_KEY=secret-token\n", encoding="utf-8"
    )
    config = load_config(project_root, "task-001")
    state = load_state(task_root)

    context = build_context(project_root, "task-001", Phase.SPEC, config, state=state)

    assert context["sections"]["task_description"] == (
        "# 实验需求\n\nAPI_KEY=[REDACTED]\n"
    )
    assert "task_description" not in context["truncation"]["omitted_sections"]


def test_plan_context_includes_imported_task_description(tmp_path: Path) -> None:
    project_root = _make_project(tmp_path)
    task_root = init_task_workspace(
        project_root, "task-001", goal="Implement the navigator."
    )
    (task_root / "TASK_DESCRIPTION.md").write_text(
        "# 实验需求\n\n实现一个 HTML 导航器。\n", encoding="utf-8"
    )
    (task_root / "SPEC.md").write_text("# Spec\n", encoding="utf-8")
    config = load_config(project_root, "task-001")
    state = load_state(task_root)
    state = replace(
        state,
        artifacts={**state.artifacts, "SPEC.md": True},
    )

    context = build_context(project_root, "task-001", Phase.PLAN, config, state=state)

    assert context["sections"]["task_description"].startswith("# 实验需求")


def test_context_without_task_description_file_stays_compatible(tmp_path: Path) -> None:
    project_root = _make_project(tmp_path)
    task_root = init_task_workspace(
        project_root, "task-001", goal="Implement the navigator."
    )
    config = load_config(project_root, "task-001")
    state = load_state(task_root)

    context = build_context(project_root, "task-001", Phase.SPEC, config, state=state)

    assert "task_description" not in context["sections"]
    assert context["context_risks"] == []
