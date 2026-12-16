"""Matched Harbor BaseAgent implementing the original TwinEnv-Bench tool loops.

Mirrors all four upstream runtime profiles in TraceLite-AI/TwinEnv-Bench (3f164fc):
- `base_container` / `host_scheduled`: `runtime/old/envbench.py` & `hardened/agent_loop.py`
- `variant_sandbox`: `runtime/new/suite_runner.py`
- `host_isolated`: `supplement/agent_loop.py` & `supplement/protocol.py` (Prompt B,
  single `bash(command)` tool, 120s command timeout, 6,000-char truncation with labelled
  stderr, step-bounded without wall-clock cap, first non-tool reply ends run, 6 retries).
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shlex
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

try:
    from harbor.agents.base import BaseAgent
    from harbor.environments.base import BaseEnvironment
    from harbor.models.agent.context import AgentContext
except ImportError:  # pragma: no cover - allows running unit tests without Harbor installed
    class BaseAgent:  # type: ignore[no-redef]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.logs_dir = kwargs.get("logs_dir")
            self.model_name = kwargs.get("model_name")

    BaseEnvironment = Any  # type: ignore[misc,assignment]
    AgentContext = Any  # type: ignore[misc,assignment]

# Prompt A: base_container / variant_sandbox / host_scheduled
SYSTEM_PROMPT = (
    "You are an autonomous software agent working inside a Linux machine. "
    "Use the bash tool to run shell commands. Your working directory is /workspace. "
    "Work until the task is fully done, then call the finish tool with a short summary."
)

# Prompt B: host_isolated (supplement/protocol.py)
SUPPLEMENT_SYSTEM_PROMPT = (
    "You are a software engineer working in a terminal on a Linux machine. Use the bash tool to inspect files, "
    "edit them and run things. Work autonomously; there is nobody to ask. When the task is completely done, "
    "reply with a short summary and no tool call."
)

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Run a bash command and return its combined stdout/stderr and exit code.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The command to run."},
                    "timeout": {
                        "type": "integer",
                        "description": "Timeout in seconds (default 180, max 600).",
                    },
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": "Call when the task is complete.",
            "parameters": {
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
            },
        },
    },
]

# Exact tool schema from runtime/new/suite_runner.py (variant_sandbox)
SUITE_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Run a shell command and return its combined stdout/stderr and exit code.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout": {"type": "integer"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": "Call when the task is complete.",
            "parameters": {
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
            },
        },
    },
]

# Exact tool schema from supplement/protocol.py (host_isolated)
SUPPLEMENT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": (
                "Run a bash command on the machine (cwd /workspace, fresh shell each call, 120 s limit). "
                "Returns stdout, stderr and the exit code."
            ),
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    }
]


def truncate_output(text: str, limit: int = 30000) -> str:
    """Match TwinEnv-Bench's head+tail 30k character tool output truncation."""
    if len(text) <= limit:
        return text
    half = limit // 2
    return (
        text[:half]
        + f"\n\n[... {len(text) - limit} characters omitted ...]\n\n"
        + text[-half:]
    )


def truncate_supplement_output(text: str) -> str:
    """Match supplement/agent_loop.py truncation (>6000 -> 3000 head + 2500 tail)."""
    if len(text) <= 6000:
        return text
    return text[:3000] + "\n...[output truncated]...\n" + text[-2500:]


def format_supplement_result(stdout: str, stderr: str, return_code: int) -> str:
    """Match supplement/agent_loop.py output formatting with labelled stderr."""
    out = stdout + (("\n[stderr]\n" + stderr) if stderr.strip() else "") + f"\n[exit code {return_code}]"
    return truncate_supplement_output(out)


def build_supplement_command(command: str, token: str) -> str:
    """Wrap a `host_isolated` command to preserve separate stderr across Harbor's merged exec stream.

    Harbor's Docker backend merges container stderr into stdout (`stderr=STDOUT`). Capturing
    stderr into a private temp file and echoing it after a per-call sentinel restores exact
    upstream `stdout` + `[stderr]` separation without affecting exit codes.
    """
    qcmd = shlex.quote(command)
    return (
        f'__te_err=$(mktemp /tmp/.te_err.XXXXXX 2>/dev/null) || {{ bash -c {qcmd}; exit $?; }}; '
        "trap 'rm -f \"$__te_err\"' EXIT; "
        f'bash -c {qcmd} 2>"$__te_err"; '
        '__te_rc=$?; '
        f"printf '\\n{token}\\n'; "
        'cat "$__te_err"; '
        'exit $__te_rc'
    )


def parse_supplement_output(stdout: str, stderr: str, token: str) -> tuple[str, str]:
    """Split stdout and stderr separated by `build_supplement_command`."""
    sep = f"\n{token}\n"
    if sep in stdout:
        out_part, _, err_part = stdout.rpartition(sep)
        return out_part, err_part
    return stdout, stderr


def build_suite_timeout_command(cmd: str, timeout_sec: int) -> str:
    """Wrap a `variant_sandbox` command with in-container `timeout` so partial stdout survives timeouts."""
    qcmd = shlex.quote(cmd)
    return (
        f"if command -v timeout >/dev/null 2>&1; then "
        f"timeout -k 5 {timeout_sec} bash -c {qcmd}; "
        f"else bash -c {qcmd}; fi"
    )


def strip_provider_prefix(model_name: str) -> str:
    """Normalize `provider/model-id` to raw OpenAI-compatible model ID when needed."""
    if "/" in model_name:
        return model_name.split("/", 1)[1]
    return model_name


def wrap_agent_command(
    command: str,
    *,
    exec_shell: str | None = None,
    exec_wrapper: str | None = None,
) -> str:
    """Apply optional variant_sandbox shell / command wrapper matching upstream suite_runner.py."""
    shell = exec_shell or "bash"
    if not exec_wrapper and shell == "bash":
        return command
    inner = f"{shell} -c {shlex.quote(command)}"
    if exec_wrapper:
        return exec_wrapper.format(inner=inner, qinner=shlex.quote(inner))
    return inner


def select_profile_protocol(runtime_profile: str | None) -> dict[str, Any]:
    """Select exact upstream system prompt, tools, retry, and truncation rules per runtime profile."""
    if runtime_profile == "host_isolated":
        return {
            "mode": "supplement",
            "system_prompt": SUPPLEMENT_SYSTEM_PROMPT,
            "tools": SUPPLEMENT_TOOLS,
            "retries": 6,
            "retry_content_filter": False,
            "nudge_on_no_tool": False,
            "command_timeout_fixed": 120,
        }
    if runtime_profile == "variant_sandbox":
        return {
            "mode": "suite",
            "system_prompt": SYSTEM_PROMPT,
            "tools": SUITE_TOOLS,
            "retries": 12,
            "retry_content_filter": True,
            "nudge_on_no_tool": True,
            "command_timeout_fixed": None,
        }
    return {
        "mode": "envbench",
        "system_prompt": SYSTEM_PROMPT,
        "tools": TOOLS,
        "retries": 12,
        "retry_content_filter": True,
        "nudge_on_no_tool": True,
        "command_timeout_fixed": None,
    }


def _load_task_metadata(environment: Any) -> dict[str, Any]:
    """Read host-side task.toml [metadata] and [agent] fields."""
    env_dir = getattr(environment, "environment_dir", None)
    if not env_dir:
        return {}
    task_toml = Path(env_dir).parent / "task.toml"
    if not task_toml.is_file():
        return {}
    try:
        cfg = tomllib.loads(task_toml.read_text(encoding="utf-8"))
        meta = dict(cfg.get("metadata") or {})
        agent_cfg = cfg.get("agent") or {}
        if "upstream_timeout_sec" not in meta and agent_cfg.get("timeout_sec"):
            meta["agent_timeout_sec"] = int(agent_cfg["timeout_sec"])
        return meta
    except Exception:  # noqa: BLE001
        return {}


def _load_host_exec_overrides(environment: Any) -> tuple[str | None, str | None]:
    """Read optional host-side task.toml [metadata] exec_shell / exec_wrapper overrides."""
    meta = _load_task_metadata(environment)
    return meta.get("exec_shell"), meta.get("exec_wrapper")


class TwinEnvParityAgent(BaseAgent):
    """Profile-matched OpenAI-compatible tool loop mirroring upstream TwinEnv-Bench."""

    def __init__(
        self,
        *args: Any,
        max_steps: int = 40,
        max_tokens: int = 32768,
        budget_sec: int | None = None,
        request_timeout_sec: int = 300,
        api_base: str | None = None,
        extra_request_body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._max_steps = max_steps
        self._max_tokens = max_tokens
        self._budget_sec = budget_sec
        self._request_timeout_sec = request_timeout_sec
        self._api_base = (
            api_base
            or getattr(self, "_base_url", None)
            or os.environ.get("TWINENV_API_URL")
            or os.environ.get("LLMGATEWAY_API_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or "https://api.llmgateway.io/v1"
        ).rstrip("/")
        self._extra_request_body = dict(extra_request_body or {})
        if not self._extra_request_body and os.environ.get("REASONING_PARAMS"):
            rp = os.environ["REASONING_PARAMS"]
            if os.path.isfile(rp):
                with open(rp, encoding="utf-8") as fh:
                    self._reasoning_map: dict[str, dict[str, Any]] = json.load(fh)
            else:
                self._reasoning_map = {}
        else:
            self._reasoning_map = {}

    @staticmethod
    def name() -> str:
        return "twinenv-parity-agent"

    def version(self) -> str | None:
        return "1.1.0"

    async def setup(self, environment: BaseEnvironment) -> None:
        return

    def _resolve_api_key(self) -> str:
        for env_var in ("TWINENV_API_KEY", "LLMGATEWAY_API_KEY", "LLM_KEY", "OPENAI_API_KEY"):
            val = os.environ.get(env_var, "").strip()
            if val:
                return val
        raise RuntimeError(
            "API key required: set TWINENV_API_KEY, LLMGATEWAY_API_KEY, LLM_KEY, or OPENAI_API_KEY."
        )

    def _call_chat_completions(
        self,
        *,
        model: str,
        api_key: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_attempts: int = 12,
        retry_content_filter: bool = True,
        linear_backoff: bool = False,
    ) -> dict[str, Any]:
        req_body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "tools": tools,
            "max_tokens": self._max_tokens,
        }
        req_body.update(self._reasoning_map.get(model, {}))
        req_body.update(self._extra_request_body)
        payload = json.dumps(req_body).encode("utf-8")
        endpoint = (
            self._api_base
            if self._api_base.endswith("/chat/completions")
            else f"{self._api_base}/chat/completions"
        )
        last_err = ""
        filtered = 0
        for attempt in range(max_attempts):
            try:
                req = urllib.request.Request(
                    endpoint,
                    data=payload,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                )
                with urllib.request.urlopen(req, timeout=self._request_timeout_sec) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                if "choices" not in data:
                    last_err = json.dumps(data)[:300]
                else:
                    finish_reason = ((data.get("choices") or [{}])[0]).get("finish_reason")
                    if retry_content_filter and finish_reason == "content_filter" and filtered < 5:
                        filtered += 1
                        time.sleep(3 * filtered)
                        continue
                    return data
            except urllib.error.HTTPError as exc:
                last_err = f"HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:500]}"
                if not linear_backoff and (
                    exc.code in (401, 402, 403, 404)
                    or (exc.code == 400 and "reasoning_content" not in last_err)
                ):
                    break
            except Exception as exc:  # noqa: BLE001
                last_err = f"{type(exc).__name__}: {exc}"
            sleep_s = 5 * (attempt + 1) if linear_backoff else min(60, 5 * (2**attempt))
            time.sleep(sleep_s)
        raise RuntimeError(f"channel error: {last_err}")

    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        if not self.model_name:
            raise RuntimeError("model_name is required for TwinEnvParityAgent")
        api_key = self._resolve_api_key()
        model = strip_provider_prefix(self.model_name)

        self.logs_dir.mkdir(parents=True, exist_ok=True)
        trace_path = self.logs_dir / "trace.jsonl"
        summary_path = self.logs_dir / "summary.json"

        meta = _load_task_metadata(environment)
        runtime_profile = meta.get("runtime_profile")
        exec_shell = meta.get("exec_shell")
        exec_wrapper = meta.get("exec_wrapper")
        proto = select_profile_protocol(runtime_profile)
        is_supp = proto["mode"] == "supplement"
        is_suite = proto["mode"] == "suite"

        # Match upstream wall-clock budget: unbounded (None) for host_isolated,
        # task timeout_sec (typically 1200s or 1500s) for all budgeted profiles.
        if is_supp:
            effective_budget: int | None = self._budget_sec
        elif self._budget_sec is not None:
            effective_budget = self._budget_sec
        elif meta.get("upstream_timeout_sec") is not None:
            effective_budget = int(meta["upstream_timeout_sec"])
        elif meta.get("agent_timeout_sec") is not None:
            effective_budget = int(meta["agent_timeout_sec"])
        else:
            effective_budget = 1200

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": proto["system_prompt"]},
            {"role": "user", "content": instruction.strip()},
        ]
        t0 = time.monotonic()
        usage = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "reasoning_tokens": 0,
            "cost": 0.0,
            "requests": 0,
        }
        steps = 0
        nudged = False
        finish_status: str | None = None
        final_summary = ""

        with trace_path.open("w", encoding="utf-8") as trace_fh:
            while steps < self._max_steps and (
                effective_budget is None or (time.monotonic() - t0) < effective_budget
            ):
                resp = await asyncio.to_thread(
                    self._call_chat_completions,
                    model=model,
                    api_key=api_key,
                    messages=messages,
                    tools=proto["tools"],
                    max_attempts=proto["retries"],
                    retry_content_filter=proto["retry_content_filter"],
                    linear_backoff=is_supp,
                )
                usage["requests"] += 1
                u = resp.get("usage") or {}
                usage["prompt_tokens"] += int(u.get("prompt_tokens") or 0)
                usage["completion_tokens"] += int(u.get("completion_tokens") or 0)
                usage["cost"] += float(u.get("cost") or 0.0)
                usage["reasoning_tokens"] += int(
                    ((u.get("completion_tokens_details") or {}).get("reasoning_tokens")) or 0
                )

                ch = resp["choices"][0]
                msg = ch["message"]
                reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
                assistant_msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": msg.get("content") or "",
                }
                if reasoning or not is_supp:
                    assistant_msg["reasoning_content"] = reasoning
                for extra_key in ("reasoning_details", "anthropic_content", "openai_response_output"):
                    if msg.get(extra_key):
                        assistant_msg[extra_key] = msg[extra_key]
                tcs = msg.get("tool_calls") or []
                if tcs:
                    assistant_msg["tool_calls"] = [
                        {
                            "id": tc["id"],
                            "type": "function",
                            "function": {
                                "name": tc["function"]["name"],
                                "arguments": tc["function"].get("arguments") or "{}",
                            },
                        }
                        for tc in tcs
                    ]
                messages.append(assistant_msg)
                trace_fh.write(
                    json.dumps(
                        {
                            "step": steps,
                            "t": round(time.monotonic() - t0, 1),
                            "upstream": resp.get("model"),
                            "finish_reason": ch.get("finish_reason"),
                            "content": assistant_msg["content"],
                            "reasoning": reasoning[:4000],
                            "tool_calls": assistant_msg.get("tool_calls"),
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                trace_fh.flush()

                if not tcs:
                    if is_supp:
                        finish_status = "done"
                        final_summary = assistant_msg["content"]
                        break
                    steps += 1
                    fr = ch.get("finish_reason")
                    if fr in ("content_filter", "length"):
                        finish_status = fr
                        break
                    if nudged:
                        finish_status = "no_tool_call"
                        break
                    nudged = True
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "If the task is complete, call the finish tool. "
                                "Otherwise, continue working."
                            ),
                        }
                    )
                    continue

                if not is_supp:
                    steps += 1

                done = False
                for tc in assistant_msg["tool_calls"]:
                    fn_name = tc["function"]["name"]
                    raw_args_str = tc["function"].get("arguments") or "{}"
                    try:
                        args = json.loads(raw_args_str)
                        if not isinstance(args, dict):
                            args = {}
                    except ValueError:
                        args = {}

                    if is_supp:
                        cmd_raw = args.get("command")
                        if fn_name != "bash" or not isinstance(cmd_raw, str) or not cmd_raw:
                            out = "[invalid arguments: need JSON with a `command` string]"
                        else:
                            stderr_token = f"__TWINENV_STDERR_{secrets.token_hex(8)}__"
                            wrapped_supp = build_supplement_command(cmd_raw, stderr_token)
                            try:
                                res = await environment.exec(
                                    command=wrapped_supp,
                                    cwd="/workspace",
                                    timeout_sec=120,
                                )
                                s_out, s_err = parse_supplement_output(
                                    res.stdout or "", res.stderr or "", stderr_token
                                )
                                out = format_supplement_result(s_out, s_err, res.return_code)
                            except (asyncio.TimeoutError, TimeoutError):
                                out = "[command timed out after 120s]"
                            except RuntimeError as exc:
                                if "timed out" in str(exc).lower():
                                    out = "[command timed out after 120s]"
                                else:
                                    raise
                    elif fn_name == "finish":
                        out = "ok"
                        done = True
                        finish_status = "finish"
                        final_summary = str(args.get("summary", ""))
                    elif fn_name == "bash":
                        timeout = max(1, min(int(args.get("timeout") or 180), 600))
                        cmd = wrap_agent_command(
                            str(args.get("command", "")),
                            exec_shell=exec_shell,
                            exec_wrapper=exec_wrapper,
                        )
                        exec_cmd = (
                            build_suite_timeout_command(cmd, timeout) if is_suite else cmd
                        )
                        outer_timeout = timeout + 15 if is_suite else timeout
                        t_cmd = time.monotonic()
                        try:
                            res = await environment.exec(
                                command=exec_cmd,
                                cwd="/workspace",
                                timeout_sec=outer_timeout,
                            )
                            elapsed = time.monotonic() - t_cmd
                            combined = (res.stdout or "") + (res.stderr or "")
                            if (
                                is_suite
                                and res.return_code in (124, 137)
                                and elapsed >= max(0.5, timeout - 0.5)
                            ):
                                out = (
                                    truncate_output(combined)
                                    + f"\n[command timed out after {timeout}s]"
                                )
                            else:
                                out = (
                                    truncate_output(combined)
                                    + f"\n[exit code: {res.return_code}]"
                                )
                        except (asyncio.TimeoutError, TimeoutError):
                            out = (
                                f"[command timed out after {timeout}s]"
                                if is_suite
                                else f"[command timed out after {timeout}s]\n[exit code: 124]"
                            )
                        except RuntimeError as exc:
                            if "timed out" in str(exc).lower():
                                out = (
                                    f"[command timed out after {timeout}s]"
                                    if is_suite
                                    else f"[command timed out after {timeout}s]\n[exit code: 124]"
                                )
                            else:
                                raise
                    else:
                        out = f"unknown tool {fn_name}"

                    messages.append(
                        {"role": "tool", "tool_call_id": tc["id"], "content": out}
                    )
                    trace_fh.write(
                        json.dumps(
                            {
                                "step": steps if is_supp else steps - 1,
                                "tool": fn_name,
                                "args": args,
                                "output": out[:8000],
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                    trace_fh.flush()

                if is_supp:
                    steps += 1

                if done:
                    break

        context.n_input_tokens = usage["prompt_tokens"]
        context.n_output_tokens = usage["completion_tokens"]
        if usage["cost"] > 0:
            context.cost_usd = usage["cost"]

        summary_path.write_text(
            json.dumps(
                {
                    "model": model,
                    "runtime_profile": runtime_profile,
                    "protocol_mode": proto["mode"],
                    "budget_sec": effective_budget,
                    "steps": steps,
                    "finish": finish_status
                    or ("max_steps" if steps >= self._max_steps else "budget"),
                    "summary": final_summary,
                    "usage": usage,
                    "wall_sec": round(time.monotonic() - t0, 1),
                },
                indent=2,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
