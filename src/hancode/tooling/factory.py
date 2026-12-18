"""Default deterministic tool registration for a configured workspace."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, cast

from hancode.core.config import HanCodeConfig
from hancode.core.errors import HanCodeError
from hancode.core.models import Phase
from hancode.core.state import load_state
from hancode.core.tool_specs import ALL_TOOL_SPECS
from hancode.policy.path_policy import PathClassifier, PathZone
from hancode.providers.base import ToolDescriptor
from hancode.storage.test_strategies import TestStrategyStore
from hancode.storage.memory import FilesystemMemoryStore
from hancode.tooling.build_tools import run_build as _run_build_tool
from hancode.tooling.checkpoint_tools import list_checkpoints
from hancode.tooling.delivery_tools import read_test_report
from hancode.tooling.learning_tools import (
    guarded_record_knowledge,
    guarded_record_review,
    record_plan,
    record_requirements,
)
from hancode.tooling.diff_tools import get_diff
from hancode.tooling.file_tools import (
    edit_file,
    list_files,
    read_file,
    redact_text,
    search_text,
    write_file,
)
from hancode.tooling.test_tools import run_tests
from hancode.tooling.registry import ToolRegistry, ToolResult
from hancode.tooling.memory_tools import (
    MemoryFreshnessChecker,
    memory_read,
    memory_search,
)
from hancode.tooling.test_strategy_tools import record_test_strategy
from hancode.tooling.test_remediation_tools import record_remediation


RunTestsTool = Callable[[str | None], ToolResult]


def _resolve_test_command(
    fallback_command: str | None, **kwargs: object
) -> tuple[str | None, dict[str, object]]:
    """Select one explicit command or the configured test-command fallback."""
    raw_command = kwargs.pop("command", fallback_command)
    command = raw_command if isinstance(raw_command, str) or raw_command is None else fallback_command
    return command, kwargs


def _run_tests_dispatch(
    config: HanCodeConfig,
    fallback_command: str | None,
    run_tests_tool: RunTestsTool | None = None,
    **kwargs: object,
) -> ToolResult:
    project_root = config.project_root
    command, remaining = _resolve_test_command(fallback_command, **kwargs)
    if config.task_root is not None:
        if not isinstance(command, str):
            return _test_strategy_failure(
                "test_strategy_invalid",
                "The registered test command is required.",
            )
        try:
            state = load_state(config.task_root)
            strategy = TestStrategyStore(project_root).validate(
                config.task_root.name,
                expected_digest=state.test_strategy_digest,
                command=command,
            )
            classifier = PathClassifier(config)
            if any(
                classifier.classify(item.path) is PathZone.PROTECTED
                for item in strategy.test_files
            ):
                return _test_strategy_failure(
                    "test_strategy_stale",
                    "A registered test file is now protected.",
                )
        except HanCodeError as exc:
            return _test_strategy_failure(
                exc.structured_error.error_code,
                exc.structured_error.message,
            )
    if run_tests_tool is not None:
        if remaining:
            return ToolResult(
                success=False,
                action_name="run_tests",
                error_summary="Unexpected run_tests arguments.",
            )
        return _redact_test_result(run_tests_tool(command))
    return run_tests(project_root, command, **cast(dict[str, Any], remaining))


def _test_strategy_failure(error_code: str, message: str) -> ToolResult:
    return ToolResult(
        success=False,
        action_name="run_tests",
        output={"strategy_error": error_code},
        error_summary=redact_text(message),
        mutation_applied=False,
    )


def _redact_test_result(result: ToolResult) -> ToolResult:
    """Keep injected test adapters under the same output redaction contract."""
    return replace(
        result,
        output=redact_text(result.output) if isinstance(result.output, str) else result.output,
        error_summary=(
            redact_text(result.error_summary)
            if result.error_summary is not None
            else None
        ),
        stdout=redact_text(result.stdout) if result.stdout is not None else None,
        stderr=redact_text(result.stderr) if result.stderr is not None else None,
        command=redact_text(result.command) if result.command is not None else None,
    )


def _run_build_dispatch(
    project_root: Path,
    fallback_command: str | None,
    **kwargs: object,
) -> ToolResult:
    """Dispatch run_build, allowing the LLM to supply an explicit ``command`` arg."""
    command, remaining = _resolve_test_command(fallback_command, **kwargs)
    return _run_build_tool(project_root, command, **cast(dict[str, Any], remaining))


def _memory_search_dispatch(
    config: HanCodeConfig,
    task_id: str,
    checker: MemoryFreshnessChecker,
    store: FilesystemMemoryStore,
    **kwargs: object,
) -> ToolResult:
    phase = load_state(config.task_root).current_phase if config.task_root else Phase.SPEC
    return memory_search(
        task_id,
        current_phase=phase,
        checker=checker,
        store=store,
        max_observation_bytes=config.max_observation_bytes,
        **cast(dict[str, Any], kwargs),
    )


def build_default_tool_registry(
    config: HanCodeConfig,
    *,
    run_tests_tool: RunTestsTool | None = None,
    project_only: bool = False,
) -> ToolRegistry:
    registry = ToolRegistry()
    project_root = config.project_root
    task_root = config.task_root

    registry.register("read_file", partial(read_file, project_root, project_only=project_only))
    registry.register("list_files", partial(list_files, project_root, project_only=project_only))
    registry.register("search_text", partial(search_text, project_root, project_only=project_only))
    registry.register("write_file", partial(write_file, project_root))
    registry.register("edit_file", partial(edit_file, project_root))
    registry.register(
        "run_tests",
        partial(
            _run_tests_dispatch,
            config,
            config.test_command,
            run_tests_tool,
        ),
    )

    # S4 tools
    if task_root is not None:
        memory_store = FilesystemMemoryStore(project_root)
        freshness_checker = MemoryFreshnessChecker(project_root, config, memory_store)
        registry.register(
            "memory_read",
            partial(
                memory_read,
                task_root.name,
                checker=freshness_checker,
                store=memory_store,
                max_observation_bytes=config.max_observation_bytes,
            ),
        )
        registry.register(
            "memory_search",
            partial(
                _memory_search_dispatch,
                config,
                task_root.name,
                freshness_checker,
                memory_store,
            ),
        )
        registry.register(
            "get_diff",
            partial(get_diff, project_root, task_root),
        )
        registry.register(
            "read_test_report",
            partial(read_test_report, project_root, task_root),
        )
        registry.register(
            "list_checkpoints",
            partial(list_checkpoints, project_root, task_root),
        )
        registry.register(
            "record_review",
            partial(guarded_record_review, project_root, task_root.name),
        )
        registry.register(
            "record_knowledge",
            partial(guarded_record_knowledge, project_root, task_root.name),
        )
        registry.register(
            "record_requirements",
            partial(record_requirements, project_root, task_root.name),
        )
        registry.register(
            "record_plan",
            partial(record_plan, project_root, task_root.name),
        )
        registry.register(
            "record_test_strategy",
            partial(record_test_strategy, config),
        )
        registry.register(
            "record_remediation",
            partial(record_remediation, config),
        )
    registry.register(
        "run_build",
        partial(_run_build_dispatch, project_root, config.build_command),
    )

    return registry


def build_default_tool_catalog(
    config: HanCodeConfig,
) -> tuple[ToolDescriptor, ...]:
    """Return the shared tool descriptors for provider prompts."""
    return tuple(
        ToolDescriptor(
            name=spec.name,
            description=spec.description,
            args_schema=spec.args_schema,
        )
        for spec in ALL_TOOL_SPECS
    )
