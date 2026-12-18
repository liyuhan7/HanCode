from pathlib import Path
from unittest.mock import Mock
import json

import pytest

from hancode.app.code_session import new_code_task
from hancode.app.recovery_service import RecoveryService
from hancode.core.errors import HanCodeError
from hancode.core.models import TaskStatus
from hancode.core.state import load_state
from hancode.storage.workspace import init_project_workspace


def setup_task(root: Path, confirm=lambda _: True, **config):
    init_project_workspace(root, "example", "course", "exercise")
    path = root / ".hancode/project.json"
    data = json.loads(path.read_text())
    data.update(config)
    path.write_text(json.dumps(data))
    (root / "src").mkdir()
    (root / "src/a.py").write_text("value = 0")
    return new_code_task(root, "change value", confirm)


def mock_pi(*tools):
    def prompt(goal, execute, output):
        for name, args in tools:
            execute(name, args)
        return 1

    return Mock(prompt=Mock(side_effect=prompt))


EDIT = (
    "edit_file",
    {
        "path": "src/a.py",
        "old_string": "value = 0",
        "new_string": "value = 1",
        "reason": "fix value",
    },
)


def test_no_verification_does_not_report_success_and_undo_restores_file(tmp_path):
    task = setup_task(tmp_path)
    state = task.run(mock_pi(EDIT), print)
    assert state.status is TaskStatus.BLOCKED
    assert state.latest_test_status == "none"
    assert (tmp_path / "src/a.py").read_text() == "value = 1"
    RecoveryService().rollback_last(tmp_path, task.task_id)
    assert (tmp_path / "src/a.py").read_text() == "value = 0"


def test_rejection_and_policy_denial_cannot_apply_edits(tmp_path):
    confirm = Mock(return_value=False)
    task = setup_task(tmp_path, confirm, approval_mode="all_source_writes")
    calls = [
        ("write_file", {"path": "assignment.md", "content": "bad", "reason": "not allowed"}),
        EDIT,
        EDIT,
    ]
    state = task.run(mock_pi(*calls), print)
    assert state.status is TaskStatus.BLOCKED
    assert not state.latest_checkpoint
    assert confirm.call_count == 1
    assert not (tmp_path / "assignment.md").exists()
    assert (tmp_path / "src/a.py").read_text() == "value = 0"


def test_steering_during_approval_cancels_the_old_write(tmp_path):
    def steer(_):
        task.interventions.submit(task.task_id, task.run_id, "stop writing")
        return True

    task = setup_task(tmp_path, steer, approval_mode="first_source_write")
    with pytest.raises(HanCodeError, match="pi_stale_action"):
        task.run(mock_pi(EDIT), print)
    state = load_state(task.path)
    assert state.status is TaskStatus.BLOCKED and state.active_run_id is None
    assert not state.latest_checkpoint
    assert (tmp_path / "src/a.py").read_text() == "value = 0"


def test_model_cannot_supply_a_test_command_or_run_shell(tmp_path):
    task = setup_task(tmp_path, test_command="python check.py")
    assert not task.execute("bash", {}).success
    assert not task.execute("run_tests", {"command": "other"}).success


def test_approved_commands_and_automatic_final_check(tmp_path):
    confirm = Mock(return_value=True)
    task = setup_task(
        tmp_path, confirm, test_command="python check.py", build_command="python check.py"
    )
    (tmp_path / "check.py").write_text("from src.a import value\nassert value==1\n")
    state = task.run(mock_pi(EDIT), print)
    assert state.latest_test_status == state.latest_build_status == "passed"
    assert state.status is TaskStatus.COMPLETED
    assert confirm.call_count == 2


def test_no_repeat_prompt_after_denied_test(tmp_path):
    confirm = Mock(return_value=False)
    task = setup_task(tmp_path, confirm, test_command="python check.py")
    state = task.run(mock_pi(EDIT, ("run_tests", {})), print)
    assert state.status is TaskStatus.BLOCKED
    assert state.tests_run == ()
    assert confirm.call_count == 1


def test_stale_or_failed_edit_is_not_completion(tmp_path):
    task = setup_task(tmp_path)
    state = task.run(mock_pi(("edit_file", {**EDIT[1], "old_string": "stale"})), print)
    assert state.status is TaskStatus.BLOCKED
    assert state.files_changed == ()
    assert (tmp_path / "src/a.py").read_text() == "value = 0"


def test_early_disconnect_releases_lock(tmp_path):
    task = setup_task(tmp_path)
    with pytest.raises(EOFError):
        task.run(Mock(prompt=Mock(side_effect=EOFError())), print)
    assert not (task.path / ".agent-loop.lock").exists()
    assert load_state(task.path).status is TaskStatus.BLOCKED


def test_course_metadata_not_exposed_by_exploration(tmp_path):
    task = setup_task(tmp_path)
    (tmp_path / ".hancode/private.md").write_text("private-lesson-content")

    def prompt(goal, execute, output):
        assert not execute("read_file", {"path": ".hancode/private.md"}).success
        assert ".hancode" not in str(execute("list_files", {}).output)
        assert "private.md" not in str(execute("search_text", {"query": "private-lesson"}).output)
        return 1

    task.run(Mock(prompt=prompt), print)


def test_cli_code_respects_description_file(tmp_path):
    from hancode.app.task_service import TaskService
    from hancode.app.code_session import CodeTask

    init_project_workspace(tmp_path, "example", "course", "exercise")
    description = tmp_path / "task.md"
    description.write_text("use public API", encoding="utf-8")
    task = TaskService().create(tmp_path, "read project", description_file=description)
    bridge = mock_pi()
    state = CodeTask(tmp_path, task.task_id, lambda _: False).run(bridge, print)
    assert "use public API" in bridge.prompt.call_args.args[0]
    assert not state.files_changed


def test_session_can_steer_at_a_tool_boundary(tmp_path):
    task = setup_task(tmp_path)
    bridge = Mock()

    def prompt(goal, execute, output):
        task.interventions.submit(task.task_id, task.run_id, "use this approach")
        assert "use this approach" in bridge.boundary()
        assert bridge.boundary() == ""
        assert execute(*EDIT).success
        return 2

    bridge.prompt.side_effect = prompt
    task.run(bridge, print)
    assert not task.interventions.prepare_context(task.task_id, task.run_id).delivery_sequences


def test_approval_expires_if_source_changed(tmp_path):
    def approve(_):
        (tmp_path / "src/a.py").write_text("changed externally")
        return True

    task = setup_task(tmp_path, approve, approval_mode="all_source_writes")
    with pytest.raises(HanCodeError, match="pi_stale_target"):
        task.run(
            mock_pi(("write_file", {"path": "src/a.py", "content": "new", "reason": "replace"})),
            print,
        )
    assert (tmp_path / "src/a.py").read_text() == "changed externally"


def test_file_links_cannot_expose_internal_content(tmp_path):
    task = setup_task(tmp_path)
    private = tmp_path / ".hancode/private.md"
    private.write_text("hidden data")
    try:
        (tmp_path / "alias").symlink_to(private)
    except OSError:
        pytest.skip("File symlink unavailable")

    def prompt(goal, execute, output):
        assert not execute("read_file", {"path": "alias"}).success
        assert "private.md" not in str(execute("list_files", {}).output)
        assert "private.md" not in str(execute("search_text", {"query": "hidden data"}).output)
        return 1

    task.run(Mock(prompt=prompt), print)


def test_automatic_check_feeds_failure_back_to_pi(tmp_path):
    confirm = Mock(return_value=True)
    task = setup_task(tmp_path, confirm, test_command="python check.py", retry_budget=1)
    (tmp_path / "check.py").write_text("from src.a import value\nassert value==2\n")
    repair = ("edit_file", {**EDIT[1], "old_string": "value = 1", "new_string": "value = 2"})
    pi = mock_pi()
    prompts = []

    def prompt(goal, execute, output, **options):
        prompts.append(goal)
        execute(*(EDIT if len(prompts) == 1 else repair))
        return 1

    pi.prompt.side_effect = prompt
    state = task.run(pi, print)
    assert state.status is TaskStatus.COMPLETED
    assert state.latest_test_status == "passed"
    assert len(prompts) == 2 and "AssertionError" in prompts[1]
    assert confirm.call_count == 1
    assert state.retry_budget_remaining == 0


def test_pause_resume_keeps_changes_and_rechecks(tmp_path):
    from hancode.app.code_session import CodeTask

    task = setup_task(tmp_path, test_command="python check.py")
    (tmp_path / "check.py").write_text("from src.a import value\nassert value==1\n")
    pi = mock_pi()

    def interrupt(goal, execute, output):
        execute(*EDIT)
        task.interventions.submit(task.task_id, task.run_id, "keep the name")
        task.pause.request()
        pi.boundary()
        pytest.fail("must stop")

    pi.prompt.side_effect = interrupt
    state = task.run(pi, print)
    assert state.status is TaskStatus.PAUSED and state.active_run_id is None
    resumed = CodeTask(tmp_path, task.task_id, lambda _: True)
    bridge = mock_pi()
    state = resumed.run(bridge, print)
    assert state.status is TaskStatus.COMPLETED and state.latest_test_status == "passed"
    assert state.checkpoint_seq == 1
    assert "keep the name" in bridge.prompt.call_args.args[0]
    assert len(resumed.learning.load_snapshot(tmp_path, task.task_id).requirements) == 1


def test_successful_checks_do_not_spend_failure_budget(tmp_path):
    task = setup_task(tmp_path, test_command="python check.py", retry_budget=0)
    (tmp_path / "check.py").write_text("print('ok')")
    state = task.run(mock_pi(("run_tests", {}), EDIT), print)
    assert state.status is TaskStatus.COMPLETED and state.test_attempt_seq == 2
