"""Deterministic, phase-scoped context construction."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import sys
from typing import Mapping

from hancode.core.config import HanCodeConfig
from hancode.core.interactions import InteractionStatus
from hancode.core.interventions import InterventionRecord, InterventionStatus as _IvStatus
from hancode.storage.checkpoints import _load_manifest, _validate_manifest_identity
from hancode.storage.delivery_evidence import DeliveryEvidenceStore
from hancode.storage.test_strategies import TestStrategyStore
from hancode.storage.test_remediations import TestRemediationStore
from hancode.core.errors import HanCodeError, StructuredError
from hancode.tooling.file_tools import redact_text
from hancode.core.models import Phase
from hancode.core.phases import build_phase_gate
from hancode.policy.path_policy import PathClassifier, PathZone
from hancode.core.state import TaskState, load_state, reconcile_state
from hancode.runtime.memory import MemoryContextPacker
from hancode.storage.memory import FilesystemMemoryStore
from hancode.storage.workspace import load_project_metadata, task_path


_REQUIRED_ARTIFACTS = {
    Phase.PLAN: ("SPEC.md",),
    Phase.CODE: ("SPEC.md", "PLAN.md"),
    Phase.TEST: ("PLAN.md",),
    Phase.REVIEW: ("SPEC.md", "PLAN.md", "TEST_REPORT.md"),
    Phase.DELIVER: ("SPEC.md", "PLAN.md", "TEST_REPORT.md", "REVIEW.md"),
}

_OMITTABLE_SECTIONS = frozenset(
    {"experience", "project_memory", "project_structure", "task_description"}
)

_TRUNCATION_ORDER = {
    Phase.SPEC: ("project_memory", "experience", "course_context", "task_description"),
    Phase.PLAN: (
        "experience",
        "project_memory",
        "project_structure",
        "course_context",
        "spec",
        "task_description",
    ),
    Phase.CODE: ("source_snippets", "protected_patterns", "plan", "spec", "remediation_scope"),
    Phase.TEST: ("checkpoint", "changed_files", "test_strategy", "plan"),
    Phase.REVIEW: ("checkpoint", "changed_files", "test_report", "plan", "spec"),
    Phase.DELIVER: ("trace_summary", "review", "test_report", "plan", "spec"),
}
_TRUNCATION_MARKER = "[TRUNCATED]"
_SENSITIVE_KEY_MARKERS = (
    "apikey",
    "authorization",
    "credential",
    "password",
    "privatekey",
    "secret",
    "token",
)
_MAX_TRACE_TRANSITION_DEPTH = 8
_ARTIFACT_NAMES = (
    "SPEC.md",
    "PLAN.md",
    "TEST_REPORT.md",
    "REVIEW.md",
    "KNOWLEDGE.md",
    "DELIVERABLES.md",
)


@dataclass(frozen=True, slots=True)
class ContextBuilder:
    """Adapt the functional context builder to the AgentLoop protocol."""

    project_root: Path
    config: HanCodeConfig
    memory_packer: MemoryContextPacker | None = None

    def build(
        self,
        *,
        task_id: str,
        phase: Phase,
        state: TaskState,
        observation: object | None = None,
        user_interventions: tuple[InterventionRecord, ...] = (),
        intervention_revision: int = 0,
    ) -> dict[str, object]:
        return build_context(
            self.project_root, task_id, phase, self.config, state=state,
            observation=observation, memory_packer=self.memory_packer,
            user_interventions=user_interventions,
            intervention_revision=intervention_revision,
        )


def build_context(
    project_root: Path,
    task_id: str,
    phase: Phase,
    config: HanCodeConfig,
    *,
    state: TaskState | None = None,
    observation: object | None = None,
    memory_packer: MemoryContextPacker | None = None,
    user_interventions: tuple[InterventionRecord, ...] = (),
    intervention_revision: int = 0,
) -> dict[str, object]:
    """Build the minimum deterministic context for one task phase."""
    resolved_project_root = project_root.resolve()
    task_root = task_path(resolved_project_root, task_id)
    _validate_context_identity(resolved_project_root, task_root, task_id, phase, config)

    current_state = load_state(task_root) if state is None else state
    if current_state.task_id != task_id:
        raise _context_error(
            "context_task_mismatch",
            "Context state does not belong to the requested task.",
            phase,
            "matching_task_state_required",
            "Load state for the requested task before building context.",
        )
    if reconcile_state(task_root, current_state).inconsistent:
        raise _context_error(
            "context_state_inconsistent",
            "Task state is inconsistent with its artifacts.",
            phase,
            "consistent_task_state_required",
            "Repair task artifacts or state before building context.",
        )

    sections: dict[str, object] = {}
    risks: list[dict[str, object]] = []
    for artifact_name in _REQUIRED_ARTIFACTS.get(phase, ()):
        sections[_artifact_section_name(artifact_name)] = _read_required_artifact(
            task_root, current_state, artifact_name, phase
        )
    if phase is Phase.SPEC:
        if current_state.goal is None:
            raise _context_error(
                "context_goal_required",
                "Spec context requires a task goal.",
                phase,
                "task_goal_required",
                "Set a non-empty task goal before entering the spec phase.",
            )
        sections["course_context"] = _read_required_course_context(
            config.hancode_root / "course_context.md", phase
        )
        _add_optional_task_description(sections, risks, task_root)
        _add_optional_project_document(
            sections, risks, config.hancode_root / "project_memory.md", "project_memory"
        )
        _add_optional_project_document(
            sections, risks, config.hancode_root / "experience.md", "experience"
        )
    if phase is Phase.PLAN:
        sections["course_context"] = _read_required_course_context(
            config.hancode_root / "course_context.md", phase
        )
        _add_optional_task_description(sections, risks, task_root)
        _add_optional_project_document(
            sections, risks, config.hancode_root / "project_memory.md", "project_memory"
        )
        _add_optional_project_document(
            sections, risks, config.hancode_root / "experience.md", "experience"
        )
        sections["project_structure"] = _project_structure(config, resolved_project_root)
        if config.test_command is not None:
            sections["test_command"] = config.test_command
    if phase is Phase.CODE:
        sections["protected_patterns"] = list(config.protected_patterns)
        writable_roots = _writable_root_paths(config, resolved_project_root)
        sections["writable_roots"] = writable_roots
        missing_writable_roots = _missing_writable_root_paths(config, resolved_project_root)
        if missing_writable_roots:
            sections["writable_roots_warning"] = {
                "missing": missing_writable_roots,
                "message": (
                    "Configured writable roots are not directories yet. "
                    "A successful write_file action creates missing parent directories."
                ),
                "next_action": (
                    "Use write_file directly under sections.writable_roots instead of "
                    "repeating list_files."
                ),
            }
        _add_source_snippets(sections, risks, resolved_project_root, current_state, config)
        if config.test_command is not None:
            sections["test_command_candidate"] = redact_text(config.test_command)
        _add_remediation_scope(sections, current_state, resolved_project_root, task_id)
    if phase in {Phase.TEST, Phase.REVIEW}:
        sections["changed_files"] = _canonical_json(
            _safe_changed_files(current_state, config, risks)
        )
        _add_checkpoint_summary(sections, risks, task_root, current_state, config, phase)
    if phase in {Phase.REVIEW, Phase.DELIVER}:
        _add_learning_evidence_catalog(sections, resolved_project_root, task_id)
    if (
        phase is Phase.REVIEW
        and current_state.latest_test_failure_digest is not None
        and current_state.latest_test_status in {"failed", "passed"}
    ):
        try:
            remediation_store = TestRemediationStore(resolved_project_root)
            failure = remediation_store.load_failure(task_id)
            if failure.digest != current_state.latest_test_failure_digest:
                raise ValueError("stale failure binding")
            failure_section = (
                "test_failure"
                if current_state.latest_test_status == "failed"
                else "last_test_failure"
            )
            sections[failure_section] = failure.to_dict()
            if current_state.latest_remediation_digest is not None:
                remediation = remediation_store.load_remediation(task_id)
                if remediation.digest != current_state.latest_remediation_digest:
                    raise ValueError("stale remediation binding")
                remediation_section = (
                    "test_remediation"
                    if current_state.latest_test_status == "failed"
                    else "last_test_remediation"
                )
                sections[remediation_section] = remediation.to_dict()
        except (HanCodeError, ValueError):
            raise _context_error(
                "test_failure_invalid",
                "The retained test failure record is missing or invalid.",
                phase,
                "valid_test_failure_required",
                "Recreate the failure record from the latest test result.",
            ) from None
    if phase is Phase.TEST:
        if current_state.test_strategy_digest is None:
            sections["test_strategy"] = {"status": "missing"}
        else:
            try:
                store = TestStrategyStore(resolved_project_root)
                strategy = store.load(task_id)
                strategy = store.validate(
                    task_id,
                    expected_digest=current_state.test_strategy_digest,
                    command=strategy.command,
                )
                sections["test_strategy"] = {
                    "status": "registered",
                    "command": redact_text(strategy.command),
                    "framework": redact_text(strategy.framework),
                    "test_files": [item.path for item in strategy.test_files],
                    "coverage": [item.to_dict() for item in strategy.coverage],
                    "digest": strategy.digest,
                }
            except HanCodeError as exc:
                sections["test_strategy"] = {
                    "status": "invalid",
                    "error_code": exc.structured_error.error_code,
                }
    if phase is Phase.DELIVER:
        sections["trace_summary"] = _read_trace_summary(
            task_root,
            task_id,
            config.max_trace_events,
            config.max_context_chars,
            phase,
            risks,
        )

    delivery_diff_present: bool | None = None
    if phase is Phase.DELIVER:
        try:
            evidence = DeliveryEvidenceStore().load(task_root)
        except HanCodeError:
            evidence = None
        delivery_diff_present = (
            evidence is not None and evidence.latest_diff_sha256 is not None
        )

    phase_gate = build_phase_gate(
        phase,
        current_state,
        delivery_diff_present=delivery_diff_present,
    )

    context: dict[str, object] = {
        "task_id": task_id,
        "phase": phase.value,
        "goal": None if current_state.goal is None else redact_text(current_state.goal),
        "task_workspace": task_root.relative_to(resolved_project_root).as_posix(),
        "artifact_targets": {
            name: f"{task_root.relative_to(resolved_project_root).as_posix()}/{name}"
            for name in _ARTIFACT_NAMES
        },
        "sections": sections,
        "runtime_state": {
            "status": current_state.status.value,
            "current_phase": current_state.current_phase.value,
            "artifacts": dict(current_state.artifacts),
            "source_edits_this_phase": current_state.source_edits_this_phase,
            "latest_test_status": current_state.latest_test_status,
            "test_status_consumed": current_state.test_status_consumed,
            "test_strategy_digest": current_state.test_strategy_digest,
            **(
                {
                    "latest_test_failure_digest": current_state.latest_test_failure_digest,
                    "latest_remediation_digest": current_state.latest_remediation_digest,
                    "test_attempt_seq": current_state.test_attempt_seq,
                    "remediation_applied": current_state.remediation_applied,
                }
                if phase in {Phase.CODE, Phase.TEST, Phase.REVIEW}
                else {}
            ),
            "retry_budget_remaining": current_state.retry_budget_remaining,
            "rollback_required": current_state.rollback_required,
            "rollback_done": current_state.rollback_done,
        },
        "runtime_environment": {
            "platform": sys.platform,
            "shell": False,
            "python_available": shutil.which("python") is not None,
            "preferred_test_runner": "python" if sys.platform == "win32" else None,
        },
        "phase_gate": phase_gate.to_dict(),
        "context_risks": risks,
        "truncation": {
            "applied": False,
            "omitted_sections": [],
            "truncated_sections": [],
        },
    }
    _add_user_interventions(context, user_interventions, intervention_revision)
    normalized_observation = _normalize_observation(observation, phase)
    if normalized_observation is not None:
        context["observation"] = normalized_observation
    if current_state.active_failure is not None:
        context["active_failure"] = current_state.active_failure.to_dict()
        context["recovery_instruction"] = {
            "mode": current_state.active_failure.recovery_mode.value,
            "forbidden_action_digest": current_state.active_failure.action_digest,
            "required": True,
        }
    interaction_history = [
        {
            "interaction_id": interaction.interaction_id,
            "phase": interaction.phase.value,
            "question": redact_text(interaction.question),
            "answer": redact_text(interaction.answer or ""),
        }
        for interaction in current_state.interactions
        if interaction.status is InteractionStatus.ANSWERED
    ]
    if interaction_history:
        context["interaction_history"] = interaction_history
    source_snippets = sections.get("source_snippets", {})
    if not isinstance(source_snippets, Mapping):
        raise AssertionError("source snippets must remain a mapping")
    packer = memory_packer or MemoryContextPacker(
        project_root=resolved_project_root,
        config=config,
        store=FilesystemMemoryStore(resolved_project_root),
    )
    context["runtime_memory"] = packer.build(
        task_id=task_id,
        phase=phase,
        state=current_state,
        observation=normalized_observation,
        source_snippets={
            key: value for key, value in source_snippets.items()
            if isinstance(key, str) and isinstance(value, str)
        },
    ).to_dict()
    try:
        return _apply_context_budget(context, phase, config.max_context_chars)
    except HanCodeError as exc:
        if (
            exc.structured_error.error_code == "context_budget_too_small"
            and "user_interventions" in context
        ):
            raise _context_error(
                "intervention_context_budget_exceeded",
                "The context budget cannot contain the required steering skeleton.",
                phase,
                "intervention_context_budget_sufficient",
                "Increase max_context_chars so steering can be delivered.",
            ) from exc
        raise


def _apply_context_budget(
    context: dict[str, object], phase: Phase, max_context_chars: int
) -> dict[str, object]:
    """Fit a context deterministically without removing required structure."""
    if len(_canonical_json(context)) <= max_context_chars:
        return context

    sections = context["sections"]
    truncation = context["truncation"]
    if not isinstance(sections, dict) or not isinstance(truncation, dict):
        raise AssertionError("context shape must remain internal and deterministic")
    omitted = truncation["omitted_sections"]
    truncated = truncation["truncated_sections"]
    if not isinstance(omitted, list) or not isinstance(truncated, list):
        raise AssertionError("truncation shape must remain internal and deterministic")
    truncation["applied"] = True

    for section_name in _TRUNCATION_ORDER[phase]:
        if section_name not in _OMITTABLE_SECTIONS or section_name not in sections:
            continue
        del sections[section_name]
        omitted.append(section_name)
        if len(_canonical_json(context)) <= max_context_chars:
            return context

    if "runtime_environment" in context:
        del context["runtime_environment"]
        omitted.append("runtime_environment")
        if len(_canonical_json(context)) <= max_context_chars:
            return context

    if "task_workspace" in context:
        del context["task_workspace"]
        omitted.append("task_workspace")
        if len(_canonical_json(context)) <= max_context_chars:
            return context

    if "artifact_targets" in context:
        del context["artifact_targets"]
        omitted.append("artifact_targets")
        if len(_canonical_json(context)) <= max_context_chars:
            return context

    if _truncate_source_snippets(sections, context, max_context_chars, truncated):
        return context

    if _trim_runtime_memory(context, max_context_chars, truncated):
        return context

    interaction_history = context.get("interaction_history")
    if isinstance(interaction_history, list):
        while len(interaction_history) > 1 and len(_canonical_json(context)) > max_context_chars:
            interaction_history.pop(0)
            omitted.append("oldest_interaction")
        if interaction_history and len(_canonical_json(context)) > max_context_chars:
            kept = interaction_history[-1]
            for field in ("question", "answer"):
                value = kept.get(field)
                if not isinstance(value, str) or len(value) <= 64:
                    continue
                kept[field] = value[:64] + _TRUNCATION_MARKER
                truncated.append(f"interaction_{field}")
                if len(_canonical_json(context)) <= max_context_chars:
                    break
        if len(_canonical_json(context)) <= max_context_chars:
            return context

    if _truncate_observation(context, max_context_chars, truncated):
        return context

    for section_name in _TRUNCATION_ORDER[phase]:
        value = sections.get(section_name)
        if not isinstance(value, str):
            continue
        truncated.append(section_name)
        best_length = _largest_fitting_prefix(
            context, section_name, value, max_context_chars
        )
        if best_length is None:
            sections[section_name] = _TRUNCATION_MARKER
        else:
            sections[section_name] = value[:best_length] + _TRUNCATION_MARKER
        if len(_canonical_json(context)) <= max_context_chars:
            return context

    raise _context_error(
        "context_budget_too_small",
        "The configured context budget cannot contain the required context skeleton.",
        phase,
        "context_budget_sufficient",
        "Increase max_context_chars or reduce the required task artifacts.",
    )


def _add_learning_evidence_catalog(
    sections: dict[str, object], project_root: Path, task_id: str
) -> None:
    from hancode.app.learning_service import LearningService

    snapshot = LearningService().load_snapshot(project_root, task_id)
    if not snapshot.requirements:
        return
    sections["learning_evidence"] = {
        "requirements": [
            {
                "id": item.id,
                "source_text": redact_text(item.source_text),
                "student_understanding": redact_text(item.student_understanding),
                "acceptance_evidence": redact_text(item.acceptance_evidence),
                "priority": redact_text(item.priority),
                "is_core": item.is_core,
            }
            for item in snapshot.requirements
        ],
        "decisions": [
            {
                "id": item.id,
                "chosen_option": redact_text(item.chosen_option),
                "rationale": redact_text(item.rationale),
                "requirement_refs": list(item.requirement_refs),
            }
            for item in snapshot.decisions
        ],
        "plan_steps": [
            {
                "id": item.id,
                "description": redact_text(item.description),
                "requirement_refs": list(item.requirement_refs),
                "planned_paths": list(item.planned_paths),
                "verification": redact_text(item.verification),
            }
            for item in snapshot.plan_steps
        ],
        "changes": [
            {
                "id": item.id,
                "changed_paths": list(item.changed_paths),
                "reason": redact_text(item.reason),
                "requirement_refs": list(item.requirement_refs),
                "plan_step_refs": list(item.plan_step_refs),
            }
            for item in snapshot.changes
        ],
        "test_attempts": [
            {
                "id": item.id,
                "status": item.status,
                "passed_count": item.passed_count,
                "failed_count": item.failed_count,
                "failure_category": item.failure_category,
                "summary": redact_text(item.summary),
                "tested_change_ids": list(item.tested_change_ids),
                "requirement_refs": list(item.requirement_refs),
            }
            for item in snapshot.test_attempts
        ],
        "failures": [
            {
                "id": item.id,
                "test_attempt_id": item.test_attempt_id,
                "category": item.category,
                "summary": redact_text(item.summary),
                "failing_tests": list(item.failing_tests),
                "affected_paths": list(item.affected_paths),
            }
            for item in snapshot.failures
        ],
        "recoveries": [
            {
                "id": item.id,
                "failure_id": item.failure_id,
                "decision": item.decision,
                "planned_paths": list(item.planned_paths),
                "reason": redact_text(item.reason),
                "rollback_required": item.rollback_required,
            }
            for item in snapshot.recoveries
        ],
    }


def _truncate_source_snippets(
    sections: dict[str, object],
    context: dict[str, object],
    max_context_chars: int,
    truncated: list[str],
) -> bool:
    raw = sections.get("source_snippets")
    if not isinstance(raw, dict):
        return False

    paths = sorted(raw, key=str.casefold, reverse=True)

    while paths and len(_canonical_json(context)) > max_context_chars:
        removed = paths.pop(0)
        raw.pop(removed, None)
        truncated.append(f"source_snippets:{removed}")

    if not raw:
        sections.pop("source_snippets", None)

    return len(_canonical_json(context)) <= max_context_chars


def _trim_runtime_memory(
    context: dict[str, object], max_context_chars: int, truncated: list[str]
) -> bool:
    memory = context.get("runtime_memory")
    if not isinstance(memory, dict):
        return len(_canonical_json(context)) <= max_context_chars
    hot_contents = memory.get("hot_contents")
    if isinstance(hot_contents, list):
        while hot_contents and len(_canonical_json(context)) > max_context_chars:
            removed = hot_contents.pop()
            if isinstance(removed, Mapping):
                truncated.append(
                    f"runtime_memory.hot_contents:{removed.get('memory_id', 'unknown')}"
                )
    directory_listings = memory.get("directory_listings")
    if isinstance(directory_listings, list):
        while directory_listings and len(_canonical_json(context)) > max_context_chars:
            removed = directory_listings.pop()
            if isinstance(removed, Mapping):
                truncated.append(
                    "runtime_memory.directory_listings:"
                    f"{removed.get('memory_id', 'unknown')}"
                )
    for key in ("recent_events", "file_index"):
        values = memory.get(key)
        if isinstance(values, list):
            while values and len(_canonical_json(context)) > max_context_chars:
                removed = values.pop(0 if key == "recent_events" else -1)
                if isinstance(removed, Mapping):
                    truncated.append(
                        f"runtime_memory.{key}:{removed.get('memory_id', 'unknown')}"
                    )
    return len(_canonical_json(context)) <= max_context_chars


def _truncate_observation(
    context: dict[str, object], max_context_chars: int, truncated: list[str]
) -> bool:
    observation = context.get("observation")
    if not isinstance(observation, dict) or len(_canonical_json(context)) <= max_context_chars:
        return len(_canonical_json(context)) <= max_context_chars
    for key in sorted(observation, key=str):
        value = observation.get(key)
        if not isinstance(value, str) or len(value) <= 64:
            continue
        observation[key] = value[:64] + _TRUNCATION_MARKER
        truncated.append(f"observation:{key}")
        if len(_canonical_json(context)) <= max_context_chars:
            return True
    return len(_canonical_json(context)) <= max_context_chars


def _largest_fitting_prefix(
    context: dict[str, object], section_name: str, value: str, max_context_chars: int
) -> int | None:
    sections = context["sections"]
    if not isinstance(sections, dict):
        raise AssertionError("context shape must remain internal and deterministic")
    original = sections[section_name]
    sections[section_name] = _TRUNCATION_MARKER
    if len(_canonical_json(context)) > max_context_chars:
        sections[section_name] = original
        return None

    low, high = 0, len(value)
    while low < high:
        midpoint = (low + high + 1) // 2
        sections[section_name] = value[:midpoint] + _TRUNCATION_MARKER
        if len(_canonical_json(context)) <= max_context_chars:
            low = midpoint
        else:
            high = midpoint - 1
    sections[section_name] = original
    return low


def _read_required_artifact(
    task_root: Path, state: TaskState, artifact_name: str, phase: Phase
) -> str:
    path = task_root / artifact_name
    if not state.artifacts[artifact_name] or not path.is_file():
        raise _context_error(
            "context_required_artifact_missing",
            f"{artifact_name} is required for the current context phase.",
            phase,
            "required_artifact_available",
            f"Create {artifact_name} and update task state before continuing.",
        )
    if _is_link(path):
        raise _context_error(
            "context_required_artifact_unreadable",
            f"{artifact_name} cannot be read as UTF-8 context.",
            phase,
            "required_artifact_readable",
            f"Repair {artifact_name} before continuing.",
        )
    try:
        return redact_text(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        raise _context_error(
            "context_required_artifact_unreadable",
            f"{artifact_name} cannot be read as UTF-8 context.",
            phase,
            "required_artifact_readable",
            f"Repair {artifact_name} before continuing.",
        ) from None


def _artifact_section_name(artifact_name: str) -> str:
    return artifact_name.removesuffix(".md").casefold()


def _add_source_snippets(
    sections: dict[str, object],
    risks: list[dict[str, object]],
    project_root: Path,
    state: TaskState,
    config: HanCodeConfig,
) -> None:
    classifier = PathClassifier(config)
    snippets: dict[str, str] = {}
    for relative_path in sorted(state.files_changed, key=str.casefold):
        if classifier.classify(relative_path) is not PathZone.SOURCE:
            continue
        path = project_root / relative_path
        if _is_link(path):
            _append_risk(risks, "source_snippet_skipped", relative_path)
            continue
        try:
            snippets[relative_path] = redact_text(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            _append_risk(risks, "source_snippet_skipped", relative_path)
    if snippets:
        sections["source_snippets"] = snippets


def _safe_changed_files(
    state: TaskState, config: HanCodeConfig, risks: list[dict[str, object]]
) -> list[str]:
    classifier = PathClassifier(config)
    safe_paths: list[str] = []
    for relative_path in sorted(state.files_changed, key=str.casefold):
        if classifier.classify(relative_path) is not PathZone.SOURCE:
            _append_risk(risks, "changed_file_skipped", redact_text(relative_path))
            continue
        safe_paths.append(redact_text(relative_path))
    return safe_paths


def _is_link(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or bool(is_junction and is_junction())


def _add_remediation_scope(
    sections: dict[str, object],
    state: TaskState,
    project_root: Path,
    task_id: str,
) -> None:
    if (
        state.latest_test_status != "failed"
        or state.latest_remediation_digest is None
    ):
        return
    try:
        remediation_store = TestRemediationStore(project_root)
        remediation = remediation_store.load_remediation(task_id)
        if remediation.digest != state.latest_remediation_digest:
            raise ValueError("stale remediation binding")
        sections["remediation_scope"] = {
            "kind": remediation.kind.value,
            "planned_paths": list(remediation.planned_paths),
            "digest": remediation.digest,
        }
    except (HanCodeError, ValueError):
        raise _context_error(
            "test_failure_invalid",
            "The retained remediation record is missing or invalid.",
            Phase.CODE,
            "valid_test_remediation_required",
            "Recreate the remediation record from the latest review decision.",
        ) from None


def _add_checkpoint_summary(
    sections: dict[str, object],
    risks: list[dict[str, object]],
    task_root: Path,
    state: TaskState,
    config: HanCodeConfig,
    phase: Phase,
) -> None:
    checkpoint_id = state.latest_checkpoint
    if checkpoint_id is None:
        risks.append(
            {
                "level": "warning",
                "message": "No checkpoint is available for the current task.",
                "mitigation": "checkpoint_missing",
            }
        )
        return
    if not checkpoint_id.startswith("ckpt-") or not checkpoint_id.removeprefix(
        "ckpt-"
    ).isdigit():
        raise _checkpoint_error(phase)

    checkpoints_root = task_root / "checkpoints"
    checkpoint_root = checkpoints_root / checkpoint_id
    manifest_path = checkpoint_root / "manifest.json"
    try:
        if (
            _is_link(checkpoints_root)
            or _is_link(checkpoint_root)
            or _is_link(manifest_path)
            or not checkpoint_root.resolve().is_relative_to(checkpoints_root.resolve())
        ):
            raise ValueError
        manifest = _load_manifest(manifest_path, phase)
        metadata = load_project_metadata(config.hancode_root / "project.json")
        project_id = metadata.get("project_id")
        if not isinstance(project_id, str):
            raise ValueError
        _validate_manifest_identity(manifest, checkpoint_id, state, project_id)
        classifier = PathClassifier(config)
        files = tuple(
            file.path for file in manifest.files
            if classifier.classify(file.path) is PathZone.SOURCE
        )
        if len(files) != len(manifest.files):
            raise ValueError
    except (HanCodeError, OSError, UnicodeError, TypeError, ValueError, json.JSONDecodeError):
        raise _checkpoint_error(phase) from None

    sections["checkpoint"] = _canonical_json(
        {
            "checkpoint_id": checkpoint_id,
            "files": sorted(files, key=str.casefold),
            "rollback_available": manifest.rollback_available,
            "status": manifest.status,
        }
    )


def _checkpoint_error(phase: Phase) -> HanCodeError:
    return _context_error(
        "context_checkpoint_invalid",
        "Latest checkpoint metadata is invalid for the current task.",
        phase,
        "valid_task_checkpoint_required",
        "Repair the current task checkpoint before building context.",
    )


def _read_trace_summary(
    task_root: Path,
    task_id: str,
    max_trace_events: int,
    max_context_chars: int,
    phase: Phase,
    risks: list[dict[str, object]],
) -> str:
    trace_path = task_root / "trace.jsonl"
    events: deque[dict[str, object]] = deque(maxlen=max_trace_events)
    try:
        if _is_link(trace_path):
            raise ValueError
        with trace_path.open(encoding="utf-8") as trace_file:
            for expected_seq, line in enumerate(trace_file, start=1):
                if len(line) > max_context_chars:
                    raise ValueError
                event = json.loads(line)
                if not isinstance(event, Mapping):
                    raise ValueError
                event_phase = event.get("phase")
                error_summary = event.get("error_summary")
                state_transition = event.get("state_transition")
                if (
                    event.get("seq") != expected_seq
                    or isinstance(event.get("seq"), bool)
                    or event.get("event_id") != f"evt-{expected_seq:06d}"
                    or event.get("task_id") != task_id
                    or not isinstance(event.get("event_type"), str)
                    or not isinstance(event_phase, str)
                    or event_phase not in {item.value for item in Phase}
                    or not isinstance(event.get("timestamp"), str)
                    or not isinstance(event.get("status"), str)
                    or (event.get("action") is not None and not isinstance(event.get("action"), Mapping))
                    or (
                        event.get("observation") is not None
                        and not isinstance(event.get("observation"), Mapping)
                    )
                    or (error_summary is not None and not isinstance(error_summary, str))
                    or (
                        state_transition is not None
                        and not isinstance(state_transition, Mapping)
                    )
                ):
                    raise ValueError
                events.append(
                    {
                        "event_id": event["event_id"],
                        "seq": expected_seq,
                        "event_type": event["event_type"],
                        "phase": event_phase,
                        "status": event["status"],
                        "error_summary": (
                            None if error_summary is None else redact_text(error_summary)
                        ),
                        "state_transition": _sanitize_trace_value(state_transition),
                    }
                )
    except (OSError, UnicodeError, TypeError, ValueError, json.JSONDecodeError):
        raise _trace_error(phase) from None
    if not events:
        risks.append(
            {
                "level": "warning",
                "message": "No trace events are available for the current task.",
                "mitigation": "trace_empty",
            }
        )
    return _canonical_json(list(events))


def _trace_error(phase: Phase) -> HanCodeError:
    return _context_error(
        "context_trace_invalid",
        "Task trace is invalid for context construction.",
        phase,
        "valid_task_trace_required",
        "Repair trace.jsonl before building context.",
    )


def _append_risk(
    risks: list[dict[str, object]], risk_code: str, relative_path: str
) -> None:
    risks.append(
        {
            "level": "warning",
            "message": f"Context source was skipped: {relative_path}.",
            "mitigation": risk_code,
        }
    )


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _add_user_interventions(
    context: dict[str, object],
    records: tuple[InterventionRecord, ...],
    revision: int,
) -> None:
    """Inject the current run's steering as a persistent, high-priority block.

    Every PENDING/DELIVERED/CONSUMED record for the active run stays in
    ``effective`` until the run ends. ``awaiting_acknowledgement`` lists the
    records not yet consumed by a committed action. The AgentLoop owns the
    snapshot; the ContextBuilder never reads the store directly.
    """
    if not records and revision == 0:
        return
    ordered = sorted(records, key=lambda record: record.sequence)
    effective = [
        {
            "intervention_id": record.intervention_id,
            "sequence": record.sequence,
            "content": redact_text(record.content),
        }
        for record in ordered
    ]
    awaiting = [
        {
            "intervention_id": record.intervention_id,
            "sequence": record.sequence,
        }
        for record in ordered
        if record.status is not _IvStatus.CONSUMED
    ]
    context["user_interventions"] = {
        "revision": revision,
        "effective": effective,
        "awaiting_acknowledgement": awaiting,
    }


def _normalize_observation(observation: object | None, phase: Phase) -> object | None:
    if observation is None:
        return None
    to_dict = getattr(observation, "to_dict", None)
    try:
        value = to_dict() if callable(to_dict) else observation
        _canonical_json(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise _context_error(
            "context_observation_invalid",
            "Feedback observation cannot be represented as JSON context.",
            phase,
            "context_observation_json_safe",
            "Repair the feedback observation before retrying the task.",
        ) from exc
    return value


def _validate_context_identity(
    project_root: Path,
    task_root: Path,
    task_id: str,
    phase: Phase,
    config: HanCodeConfig,
) -> None:
    if (
        config.project_root.resolve() != project_root
        or config.allowed_workspace_root.resolve() != project_root
        or config.hancode_root.resolve() != project_root / ".hancode"
    ):
        raise _context_error(
            "context_workspace_mismatch",
            "Context configuration does not belong to the requested project.",
            phase,
            "matching_project_config_required",
            "Load configuration from the requested project workspace.",
        )
    if config.task_root is None or config.task_root.resolve() != task_root:
        raise _context_error(
            "context_task_mismatch",
            "Context configuration does not belong to the requested task.",
            phase,
            "matching_task_config_required",
            f"Load configuration for task {task_id} before building context.",
        )


def _add_optional_task_description(
    sections: dict[str, object],
    risks: list[dict[str, object]],
    task_root: Path,
) -> None:
    # Imported description files are opt-in: a missing file is normal for
    # legacy tasks and must not surface as a context risk.
    description_path = task_root / "TASK_DESCRIPTION.md"
    if _is_link(description_path) or not description_path.is_file():
        return
    _add_optional_project_document(
        sections, risks, description_path, "task_description"
    )


def _add_optional_project_document(
    sections: dict[str, object],
    risks: list[dict[str, object]],
    path: Path,
    section_name: str,
) -> None:
    try:
        if _is_link(path) or not path.is_file():
            raise OSError
        sections[section_name] = redact_text(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        risks.append(
            {
                "level": "warning",
                "message": f"Optional context section is unavailable: {section_name}.",
                "mitigation": f"Restore {path.name} before relying on this context.",
            }
        )


def _read_required_course_context(path: Path, phase: Phase) -> str:
    try:
        if _is_link(path) or not path.is_file():
            raise OSError
        return redact_text(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        raise _context_error(
            "context_required_artifact_missing",
            "Course context is required for the current context phase.",
            phase,
            "course_context_required",
            "Restore course_context.md before building context.",
        ) from None


def _project_structure(config: HanCodeConfig, project_root: Path) -> str:
    """Expose configured source roots without scanning arbitrary workspace files."""
    return _canonical_json({"writable_roots": _writable_root_paths(config, project_root)})


def _writable_roots(config: HanCodeConfig, project_root: Path) -> str:
    return _canonical_json(_writable_root_paths(config, project_root))


def _writable_root_paths(config: HanCodeConfig, project_root: Path) -> list[str]:
    roots: list[str] = []
    for writable_root in config.writable_roots:
        try:
            roots.append(writable_root.resolve().relative_to(project_root).as_posix())
        except (OSError, RuntimeError, ValueError):
            continue
    return sorted(roots, key=str.casefold)


def _missing_writable_root_paths(config: HanCodeConfig, project_root: Path) -> list[str]:
    missing: list[str] = []
    for writable_root in config.writable_roots:
        try:
            relative = writable_root.resolve().relative_to(project_root).as_posix()
            if not writable_root.is_dir():
                missing.append(relative)
        except (OSError, RuntimeError, ValueError):
            continue
    return sorted(set(missing), key=str.casefold)


def _sanitize_trace_value(value: object, depth: int = 0) -> object:
    if depth > _MAX_TRACE_TRANSITION_DEPTH:
        raise ValueError
    if isinstance(value, Mapping):
        return {
            str(key): "[REDACTED]"
            if _is_sensitive_key(str(key))
            else _sanitize_trace_value(nested_value, depth + 1)
            for key, nested_value in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_trace_value(item, depth + 1) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def _is_sensitive_key(key: str) -> bool:
    normalized = "".join(character for character in key.casefold() if character.isalnum())
    return any(marker in normalized for marker in _SENSITIVE_KEY_MARKERS)


def _context_error(
    error_code: str,
    message: str,
    phase: Phase,
    denied_rule: str,
    suggested_fix: str,
) -> HanCodeError:
    return HanCodeError(
        StructuredError(
            error_code=error_code,
            message=message,
            phase=phase.value,
            denied_rule=denied_rule,
            suggested_fix=suggested_fix,
        )
    )
