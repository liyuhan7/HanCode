"""Line-delimited requests to a session-scoped Pi SDK process."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from typing import IO, Any

from hancode.core.config import HanCodeConfig
from hancode.core.errors import HanCodeError, StructuredError
from hancode.core.tool_specs import TOOL_SPEC_BY_NAME
from hancode.tooling.file_tools import redact_text
from hancode.tooling.registry import ToolResult

READS = {"read_file", "list_files", "search_text"}
WRITES = {"write_file", "edit_file"}
TOOLS = READS | WRITES | {"run_tests", "run_build"}
Message = dict[str, Any]
Handler = Callable[[str, dict[str, object]], ToolResult]


def tool_feedback(result: ToolResult, byte_limit: int) -> str:
    text = json.dumps(result.output, ensure_ascii=False) if result.output is not None else ""
    text = "\n".join(filter(None, [result.error_summary, text, result.stdout, result.stderr]))
    encoded = redact_text(text).encode()
    budget = byte_limit
    if len(encoded) > budget:
        text = encoded[:budget].decode(errors="ignore") + "\n[truncated]"
    else:
        text = encoded.decode()
    return text


def pi_error(code: str, message: str) -> HanCodeError:
    return HanCodeError(
        StructuredError(
            f"pi_{code}",
            message,
            "code",
            "pi_session",
            "检查 Node、Pi SDK、模型服务及任务状态后重试。",
        )
    )


def _sdk_root() -> Path:
    explicit = os.getenv("HANCODE_PI_SDK")
    if explicit:
        roots = [Path(explicit)]
    else:
        launcher = shutil.which("pi")
        prefix = Path(launcher).absolute().parent if launcher else Path.home() / ".local/bin"
        package = Path("node_modules/@earendil-works/pi-coding-agent")
        roots = [prefix / package, prefix.parent / "lib" / package]
    for root in roots:
        if root.is_absolute() and (root / "dist/index.js").is_file():
            return root.resolve()
    raise pi_error(
        "sdk_missing",
        "未找到 Pi SDK，请安装 @earendil-works/pi-coding-agent 或设置 HANCODE_PI_SDK。",
    )


def _tools(config: HanCodeConfig) -> list[Message]:
    tools = []
    for name in sorted(TOOLS):
        spec = TOOL_SPEC_BY_NAME[name]
        schema: Message = dict(spec.args_schema)
        description = spec.description.split(". ")[0]
        if name in WRITES:
            schema = {
                **schema,
                "properties": {
                    **schema["properties"],
                    "reason": {"type": "string", "minLength": 1},
                },
                "required": [*schema["required"], "reason"],
            }
        if name in {"run_tests", "run_build"}:
            if not (config.test_command if name == "run_tests" else config.build_command):
                continue
            schema = {"type": "object", "properties": {}, "additionalProperties": False}
            description = "Run the configured project " + name[4:] + ". No arguments."
        tools.append(
            dict(name=name, description=description, parameters=schema, readOnly=name in READS)
        )
    return tools


class PiBridge:
    def __init__(self, config: HanCodeConfig, reader: IO[str], writer: IO[str]):
        self.config = config
        self.boundary: Callable[[], str] = lambda: ""
        self._writer = writer
        self._messages: Queue[Message] = Queue()
        self._reader = Thread(target=self._receive, args=(reader,), daemon=True)
        self._reader.start()

    def _receive(self, stream: IO[str]) -> None:
        try:
            for line in stream:
                msg = json.loads(line)
                if not isinstance(msg, dict):
                    break
                self._messages.put(msg)
        except (ValueError, OSError):
            pass
        finally:
            self._messages.put({"type": "closed"})

    def _send(self, **fields: object) -> None:
        try:
            self._writer.write(json.dumps(fields) + "\n")
            self._writer.flush()
        except OSError as exc:
            raise pi_error("disconnected", "Pi 进程连接已中断。") from exc

    def _next(self) -> Message:
        try:
            msg = self._messages.get(timeout=self.config.provider_timeout_seconds + 5)
        except Empty as exc:
            raise pi_error("timeout", "等待 Pi 响应超时。") from exc
        if msg.get("type") in ("closed", "error"):
            raise pi_error("worker_failed", "Pi 未能完成请求，请检查 SDK 版本及模型配置。")
        return msg

    def initialize(self, key: str) -> None:
        cfg = self.config
        self._send(
            type="init",
            key=key,
            model=cfg.model_name,
            baseUrl=cfg.provider_base_url,
            tools=_tools(cfg),
            maxTokens=cfg.provider_max_output_tokens,
            maxSteps=cfg.max_steps,
            retries=cfg.provider_max_retries,
            contextWindow=max(8192, cfg.max_context_chars // 2),
            timeout=cfg.provider_timeout_seconds,
        )
        if self._next().get("type") != "ready":
            raise pi_error("handshake", "Pi 初始化失败。")

    def _reply(self, seq: int, result: ToolResult) -> None:
        text = tool_feedback(result, self.config.max_observation_bytes)
        self._send(type="result", id=seq, ok=result.success, text=text)

    def _read_done(self, seq: int, _: Future[ToolResult]) -> None:
        self._messages.put({"type": "read_done", "id": seq})

    def prompt(
        self,
        text: str,
        execute: Handler,
        output: Callable[[str], None],
        *,
        max_steps: int | None = None,
    ) -> int:
        self._send(type="prompt", text=text, maxSteps=max_steps or self.config.max_steps)
        active: dict[int, Future[ToolResult]] = {}
        with ThreadPoolExecutor(max_workers=4) as pool:
            while True:
                msg = self._next()
                kind = msg.get("type")
                if kind == "delta":
                    output(msg["text"])
                elif kind == "boundary":
                    self._send(type="result", id=msg["id"], ok=True, text=self.boundary())
                elif kind == "tool":
                    seq, name, args = msg["id"], msg["name"], msg["args"]
                    if name in READS:
                        job = pool.submit(execute, name, args)
                        active[seq] = job
                        job.add_done_callback(partial(self._read_done, seq))
                    elif not active:
                        self._reply(seq, execute(name, args))
                    else:
                        raise pi_error("overlap", "仍有读取任务，禁止并发修改。")
                elif kind == "read_done":
                    self._reply(msg["id"], active.pop(msg["id"]).result())
                elif kind == "done" and not active:
                    if not msg["ok"]:
                        raise pi_error("incomplete", f"模型未正常结束 ({msg['reason']})。")
                    return int(msg["turns"])
                else:
                    raise pi_error("protocol", "收到无效的 Pi 消息。")


@contextmanager
def open_pi(config: HanCodeConfig, key: str) -> Iterator[PiBridge]:
    node = shutil.which("node")
    if not node:
        raise pi_error("node_missing", "请安装 Node.js 22.19 或更高版本。")
    worker = Path(__file__).with_name("pi_worker.mts")
    # The project cannot supply a plugin, a node preload, or an alternate SDK.
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "PATH",
            "HOME",
            "SYSTEMROOT",
            "USERPROFILE",
            "TEMP",
            "TMP",
            "APPDATA",
            "LOCALAPPDATA",
            "LANG",
            "NODE_EXTRA_CA_CERTS",
        }
    }
    env["PI_OFFLINE"] = "1"
    with subprocess.Popen(
        [node, "--experimental-strip-types", str(worker), str(_sdk_root())],
        cwd=worker.parent,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    ) as proc:
        assert proc.stdin and proc.stdout
        bridge = PiBridge(config, proc.stdout, proc.stdin)
        try:
            bridge.initialize(key)
            yield bridge
        finally:
            try:
                proc.stdin.close()
            except BrokenPipeError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            bridge._reader.join(timeout=1)
