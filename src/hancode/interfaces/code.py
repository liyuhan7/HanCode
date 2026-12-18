"""Terminal host for a live, course-aware Pi session."""

from __future__ import annotations

from pathlib import Path
from contextlib import closing

import typer

from hancode.app.code_session import CodeTask, CodeConversation, new_code_task
from hancode.app.change_inspection_service import ChangeInspectionService
from hancode.app.recovery_service import RecoveryService
from hancode.core.models import TaskStatus
from hancode.runtime.pi_bridge import pi_error


def _confirm(preview: str) -> bool:
    try:
        return typer.confirm(preview, default=False)
    except (EOFError, typer.Abort):
        return False


def code(root: Path, goal: str | None, task_id: str | None) -> int:
    root = root.resolve()
    if goal is not None and task_id is not None:
        raise pi_error("input", "需求与 --task-id 只能选择一个。")
    interactive = goal is None and task_id is None
    latest: CodeTask | None = None
    previous_edit: CodeTask | None = None
    with closing(CodeConversation(root)) as conversation:
        conversation.start()
        if interactive:
            typer.echo("HanCode · Pi    /diff  /report  /undo  /exit")
        while True:
            if interactive:
                try:
                    goal = input("› ").strip()
                except EOFError:
                    return 0
                if goal == "/exit":
                    return 0
                if not goal:
                    continue
                if goal == "/diff":
                    if previous_edit is None:
                        typer.echo("本会话尚未修改文件。")
                    else:
                        diff = ChangeInspectionService().get_diff(root, previous_edit.task_id)
                        for file in diff.files:
                            typer.echo(file.unified_diff or file.path)
                    continue
                if goal == "/report":
                    task = previous_edit or latest
                    if task:
                        warnings = task.report()
                        typer.echo(str(task.path))
                        for detail in warnings:
                            typer.echo(detail)
                        for name in (
                            "SPEC.md",
                            "PLAN.md",
                            "IMPLEMENTATION.md",
                            "TEST_REPORT.md",
                            "DELIVERABLES.md",
                        ):
                            if (task.path / name).is_file():
                                typer.echo(name)
                    else:
                        typer.echo("暂无任务。")
                    continue
                if goal == "/undo":
                    if previous_edit is None:
                        typer.echo("本会话没有可回退的修改。")
                        continue
                    recovery = RecoveryService()
                    preview = recovery.preview_last(root, previous_edit.task_id)
                    if preview.available and _confirm(f"恢复最近一次写入 {preview.files}？"):
                        recovery.rollback_last(
                            root,
                            previous_edit.task_id,
                            expected_checkpoint_id=preview.checkpoint_id,
                        )
                        conversation.close()
                        typer.echo("已回退最近一次写入。旧上下文已清空。")
                        previous_edit = None
                    continue
            latest = (
                CodeTask(root, task_id, _confirm)
                if task_id
                else new_code_task(root, goal or "", _confirm)
            )
            typer.echo(f"[{latest.task_id}]")
            state = conversation.run(latest, lambda chunk: typer.echo(chunk, nl=False))
            if state.files_changed:
                previous_edit = latest
            typer.echo(
                f"\n{state.status.value} · 修改 {len(state.files_changed)} 个文件 · "
                f"测试 {state.latest_test_status}"
            )
            if not interactive:
                return 0 if state.status is TaskStatus.COMPLETED else 3
