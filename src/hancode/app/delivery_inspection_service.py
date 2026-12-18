"""DeliveryInspectionService — structured test report parsing (S4-R3)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from hancode.app.delivery_service import DeliveryService
from hancode.app.learning_service import LearningService
from hancode.core.delivery_evidence import RequirementCoverage
from hancode.core.errors import HanCodeError, StructuredError
from hancode.core.models import TaskStatus
from hancode.core.state import load_state, reconcile_state
from hancode.storage.workspace import task_path
from hancode.tooling.delivery_tools import read_test_report


@dataclass(frozen=True, slots=True)
class TestReportSummary:
    status: str
    command: str | None
    passed_count: int | None
    failed_count: int | None
    content: str
    truncated: bool
    failure_category: str | None = None
    summary: str | None = None
    next_action_hint: str | None = None


@dataclass(frozen=True, slots=True)
class DeliverySummary:
    task_id: str
    status: str
    blockers: tuple[str, ...]
    latest_test_status: str
    latest_build_status: str
    requirements: tuple[RequirementCoverage, ...]
    knowledge_count: int
    artifacts: Mapping[str, bool]
    export_ready: bool


class DeliveryInspectionService:
    """Read and parse TEST_REPORT.md through the safe read_test_report tool."""

    def read_test_report(
        self,
        project_root: Path,
        task_id: str,
    ) -> TestReportSummary:
        task_root = task_path(project_root, task_id)
        result = read_test_report(project_root, task_root)
        if not result.success:
            raise HanCodeError(
                StructuredError(
                    error_code="delivery_test_report_unavailable",
                    message=result.error_summary or "Test report is not available.",
                    phase="test",
                    denied_rule="test_report_required",
                    suggested_fix="Run tests first to generate a test report.",
                )
            )
        output = result.output
        if not isinstance(output, dict):
            raise HanCodeError(
                StructuredError(
                    error_code="delivery_test_report_invalid",
                    message="Test report returned an invalid result.",
                    phase="test",
                    denied_rule="test_report_required",
                    suggested_fix="Regenerate the test report by running tests.",
                )
            )
        return TestReportSummary(
            status=str(output.get("status", "unknown")),
            command=output.get("command") if isinstance(output.get("command"), str) else None,
            passed_count=output.get("passed_count") if isinstance(output.get("passed_count"), int) else None,
            failed_count=output.get("failed_count") if isinstance(output.get("failed_count"), int) else None,
            content=str(output.get("content", "")),
            truncated=bool(output.get("truncated", False)),
            failure_category=output.get("failure_category") if isinstance(output.get("failure_category"), str) else None,
            summary=output.get("summary") if isinstance(output.get("summary"), str) else None,
            next_action_hint=output.get("next_action_hint") if isinstance(output.get("next_action_hint"), str) else None,
        )

    def read_delivery_summary(
        self,
        project_root: Path,
        task_id: str,
    ) -> DeliverySummary:
        """Read the delivery gate inputs without generating any artifact."""
        task_root = task_path(project_root, task_id)
        state = reconcile_state(task_root, load_state(task_root))
        decision = DeliveryService().get_result(project_root, task_id)
        ready = decision.status is TaskStatus.COMPLETED and state.status is TaskStatus.COMPLETED
        knowledge_count = len(decision.knowledge_items)
        if decision.learning_contract_status != "unknown":
            snapshot = LearningService().load_snapshot(project_root, task_id)
            knowledge_count = len(snapshot.knowledge_cards)
        return DeliverySummary(
            task_id=task_id,
            status=decision.status.value,
            blockers=decision.blockers,
            latest_test_status=state.latest_test_status,
            latest_build_status=decision.latest_build_status,
            requirements=decision.requirements,
            knowledge_count=knowledge_count,
            artifacts=dict(state.artifacts),
            export_ready=ready,
        )
