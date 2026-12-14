"""Matched Harbor BaseAgent implementing the original TwinEnv-Bench bash/finish tool loop.

Mirrors `runtime/old/envbench.py`, `runtime/new/suite_runner.py`, and `hardened/agent_loop.py`
in TraceLite-AI/TwinEnv-Bench (Contract v1 Scenario 3 custom agent for exact parity).
"""

from __future__ import annotations

import asyncio
import json
import os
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

SYSTEM_PROMPT = (
    "You are an autonomous software agent working inside a Linux machine. "
    "Use the bash tool to run shell commands. Your working directory is /workspace. "
    "Work until the task is fully done, then call the finish tool with a short summary."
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


def _load_host_exec_overrides(environment: Any) -> tuple[str | None, str | None]:
    """Read optional host-side task.toml [metadata] exec_shell / exec_wrapper overrides."""
    env_dir = getattr(environment, "environment_dir", None)
    if not env_dir:
        return None, None
    task_toml = Path(env_dir).parent / "task.toml"
    if not task_toml.is_file():
        return None, None
    try:
        cfg = tomllib.loads(task_toml.read_text(encoding="utf-8"))
        meta = cfg.get("metadata") or {}
        return meta.get("exec_shell"), meta.get("exec_wrapper")
    except Exception:  # noqa: BLE001
        return None, None


class TwinEnvParityAgent(BaseAgent):
    """Minimal bash/finish OpenAI-compatible tool loop matching upstream TwinEnv-Bench."""

    def __init__(
        self,
        *args: Any,
        max_steps: int = 40,
        max_tokens: int = 32768,
        budget_sec: int = 1500,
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
        return "1.0.0"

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
    ) -> dict[str, Any]:
        req_body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "tools": TOOLS,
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
        for attempt in range(12):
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
                finish_reason = ((data.get("choices") or [{}])[0]).get("finish_reason")
                if finish_reason == "content_filter" and filtered < 5:
                    filtered += 1
                    time.sleep(3 * filtered)
                    continue
                return data
            except urllib.error.HTTPError as exc:
                last_err = f"HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:500]}"
                if exc.code in (401, 402, 403, 404) or (
                    exc.code == 400 and "reasoning_content" not in last_err
                ):
                    break
            except Exception as exc:  # noqa: BLE001
                last_err = f"{type(exc).__name__}: {exc}"
            time.sleep(min(60, 5 * (2**attempt)))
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

        exec_shell, exec_wrapper = _load_host_exec_overrides(environment)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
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
            while steps < self._max_steps and (time.monotonic() - t0) < self._budget_sec:
                resp = await asyncio.to_thread(
                    self._call_chat_completions,
                    model=model,
                    api_key=api_key,
                    messages=messages,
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
                    "reasoning_content": reasoning,
                }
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
                steps += 1

                if not tcs:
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

                done = False
                for tc in assistant_msg["tool_calls"]:
                    fn_name = tc["function"]["name"]
                    try:
                        args = json.loads(tc["function"].get("arguments") or "{}")
                    except ValueError:
                        args = {}
                    if fn_name == "finish":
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
                        try:
                            res = await environment.exec(
                                command=cmd,
                                cwd="/workspace",
                                timeout_sec=timeout,
                            )
                            combined = (res.stdout or "") + (res.stderr or "")
                            out = truncate_output(combined) + f"\n[exit code: {res.return_code}]"
                        except (asyncio.TimeoutError, TimeoutError):
                            out = f"[command timed out after {timeout}s]\n[exit code: 124]"
                        except RuntimeError as exc:
                            if "timed out" in str(exc).lower():
                                out = f"[command timed out after {timeout}s]\n[exit code: 124]"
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
                                "step": steps - 1,
                                "tool": fn_name,
                                "args": args,
                                "output": out[:8000],
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                    trace_fh.flush()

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
