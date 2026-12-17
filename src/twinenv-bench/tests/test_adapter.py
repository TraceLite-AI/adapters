"""Unit and regression tests for the Harbor TwinEnv-Bench adapter."""

from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path

from twinenv_bench.adapter import TwinEnvBenchAdapter, select_parity_task_ids
from twinenv_bench.agent import (
    SUITE_TOOLS,
    SUPPLEMENT_SYSTEM_PROMPT,
    SUPPLEMENT_TOOLS,
    format_supplement_result,
    select_profile_protocol,
    strip_provider_prefix,
    truncate_output,
    truncate_supplement_output,
    wrap_agent_command,
)


def _make_synthetic_twinenv_repo(root: Path) -> Path:
    src = root / "TwinEnv-Bench"
    tasks_dir = src / "data" / "tasks"
    rows = []
    for idx, (tid, mech, layer, prof) in enumerate(
        [
            ("E1.2-01-demo-a", "E1.2.line_ending", "E1", "base_container"),
            ("E1.2-02-demo-b", "E1.2.line_ending", "E1", "base_container"),
            ("E3.1-01-demo-c", "E3.1.version", "E3", "base_container"),
            ("E3.1-02-demo-d", "E3.1.version", "E3", "base_container"),
        ]
    ):
        td = tasks_dir / tid
        (td / "workspace").mkdir(parents=True)
        (td / "solution").mkdir(parents=True)
        (td / "workspace" / "input.txt").write_text(f"hello-{idx}\n", encoding="utf-8")
        (td / "solution" / "ref.sh").write_text("#!/usr/bin/env bash\necho ok > /workspace/out.txt\n", encoding="utf-8")
        (td / "verify.sh").write_text(
            "#!/usr/bin/env bash\ntest -f /workspace/out.txt || { echo 'FAIL: missing out.txt'; exit 1; }\n",
            encoding="utf-8",
        )
        cells = {
            "base": {"env": {"TZ": "UTC"}, "user": "root"},
            "target": {"env": {"TZ": "America/New_York"}, "user": "root"},
        }
        (td / "task.json").write_text(
            json.dumps({"id": tid, "verify_user": "root", "verify_timeout": 120, "cells": cells}),
            encoding="utf-8",
        )
        rows.append(
            {
                "task_id": tid,
                "prompt": f"Solve {tid} in /workspace.",
                "canonical_layer": layer,
                "canonical_group": mech.rsplit(".", 1)[0],
                "canonical_dimension": mech,
                "exposure_regime": "deployment_latent",
                "runtime_profile": prof,
                "timeout_sec": 600,
                "cells_json": json.dumps(cells),
            }
        )
    (src / "data" / "tasks.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )
    return src


def test_full_and_parity_split_generation_from_templates(tmp_path: Path) -> None:
    src = _make_synthetic_twinenv_repo(tmp_path)

    out_full = tmp_path / "out_full"
    adapter_full = TwinEnvBenchAdapter(out_full, source_dir=src, split="full")
    gen_full = adapter_full.generate(overwrite=True)
    assert len(gen_full) == 8  # 4 tasks x 2 cells

    out_parity = tmp_path / "out_parity"
    adapter_parity = TwinEnvBenchAdapter(out_parity, source_dir=src, split="parity")
    assert adapter_parity.list_task_ids() == ["E1.2-01-demo-a", "E3.1-01-demo-c"]
    gen_parity = adapter_parity.generate(overwrite=True)
    assert len(gen_parity) == 4  # 2 mechanisms x 2 cells

    sample_dir = out_parity / "e1-2-01-demo-a-target"
    cfg = tomllib.loads((sample_dir / "task.toml").read_text(encoding="utf-8"))
    assert cfg["task"]["name"] == "tracelite-ai/twinenv-bench__e1-2-01-demo-a-target"
    assert cfg["task"]["authors"][0]["name"] == "TraceLite AI"
    assert cfg["metadata"]["cell"] == "target"
    assert (sample_dir / "instruction.md").read_text(encoding="utf-8").strip() == "Solve E1.2-01-demo-a in /workspace."
    assert (sample_dir / "environment" / "Dockerfile").is_file()
    assert (sample_dir / "solution" / "solve.sh").is_file()
    assert (sample_dir / "tests" / "test.sh").is_file()


def test_test_sh_distinguishes_assertion_fail_from_infra_error(tmp_path: Path) -> None:
    """Regression test: test.sh must score normal FAIL rc=1 as 0, but omit reward.txt on rc>=126 or crash."""
    tpl = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "twinenv_bench"
        / "task-template"
        / "tests"
        / "test.sh"
    ).read_text(encoding="utf-8")

    # Test with sandboxed paths substituted into a copy of the template script
    def run_case(verify_body: str) -> tuple[int, str | None]:
        case_dir = tmp_path / f"case_{abs(hash(verify_body))}"
        ws = case_dir / "workspace"
        tests = case_dir / "tests"
        stage = case_dir / "stage"
        logs = case_dir / "logs" / "verifier"
        for d in (ws, tests, stage, logs):
            d.mkdir(parents=True, exist_ok=True)
        vsh = tests / "verify.sh"
        vsh.write_text(verify_body, encoding="utf-8")
        vsh.chmod(0o755)
        (logs / "reward.txt").write_text("stale\n", encoding="utf-8")

        script = (
            tpl.replace("/logs/verifier", str(logs))
            .replace("/opt/stage", str(stage))
            .replace("/tests", str(tests))
            .replace("/workspace", str(ws))
            .format(verify_command=f"bash {vsh}")
        )
        tsh = tests / "test.sh"
        tsh.write_text(script, encoding="utf-8")
        tsh.chmod(0o755)
        proc = subprocess.run(["bash", str(tsh)], capture_output=True, text=True, check=False)
        rw = (logs / "reward.txt").read_text(encoding="utf-8").strip() if (logs / "reward.txt").exists() else None
        return proc.returncode, rw

    # 1. Normal pass -> rc=0, reward="1"
    rc, rw = run_case("#!/usr/bin/env bash\nexit 0\n")
    assert rc == 0 and rw == "1"

    # 2. Normal deterministic assertion fail (rc=1) -> rc=0, reward="0"
    rc, rw = run_case("#!/usr/bin/env bash\necho 'FAIL: wrong output'\nexit 1\n")
    assert rc == 0 and rw == "0"

    # 3. Signal / OOM / exec infrastructure failure (rc=137) -> non-zero exit, NO reward.txt
    rc, rw = run_case("#!/usr/bin/env bash\nexit 137\n")
    assert rc == 137 and rw is None

    # 4. Command not found (rc=127) -> non-zero exit, NO reward.txt
    rc, rw = run_case("#!/usr/bin/env bash\nexit 127\n")
    assert rc == 127 and rw is None

    # 5. Unexpected crash exit code without FAIL: verdict (rc=42) -> non-zero exit, NO reward.txt
    rc, rw = run_case("#!/usr/bin/env bash\necho 'segfault'\nexit 42\n")
    assert rc == 42 and rw is None

    # 6. Python unhandled exception (rc=1 without column-0 FAIL:) -> non-zero exit, NO reward.txt
    rc, rw = run_case("#!/usr/bin/env bash\npython3 -c 'raise RuntimeError(\"FAIL: inside traceback\")'\n")
    assert rc == 1 and rw is None

    # 7. Bash syntax error (rc=2 without column-0 FAIL:) -> non-zero exit, NO reward.txt
    rc, rw = run_case("#!/usr/bin/env bash\nif then\n")
    assert rc == 2 and rw is None

    # 8. Upstream judge/fixture setup failure even when printing FAIL: -> non-zero exit, NO reward.txt
    rc, rw = run_case("#!/usr/bin/env bash\necho 'FAIL: could not create judge batch'\nexit 1\n")
    assert rc == 1 and rw is None
    rc, rw = run_case("#!/usr/bin/env bash\necho 'FAIL: judge data'\nexit 1\n")
    assert rc == 1 and rw is None


def test_parity_agent_helpers() -> None:
    assert strip_provider_prefix("deepseek/deepseek-v4.1-flash") == "deepseek-v4.1-flash"
    assert strip_provider_prefix("hy4-flash") == "hy4-flash"
    assert truncate_output("short", 100) == "short"
    big = "A" * 50 + "B" * 50
    trunc = truncate_output(big, 40)
    assert "60 characters omitted" in trunc
    assert trunc.startswith("A" * 20)
    assert trunc.endswith("B" * 20)
    assert select_parity_task_ids(
        [
            {"task_id": "b", "canonical_dimension": "m1"},
            {"task_id": "a", "canonical_dimension": "m1"},
            {"task_id": "z", "canonical_dimension": "m2"},
        ]
    ) == ["a", "z"]


def test_variant_wrapper_propagates_into_test_sh(tmp_path: Path) -> None:
    """Ensure variant_sandbox command wrappers (e.g. env-minimal, tty-pty) wrap verify.sh in test.sh."""
    src = _make_synthetic_twinenv_repo(tmp_path)
    # Create a minimal variants.py defining base + env-minimal
    vpy = src / "runtime" / "new" / "sandbox" / "variants.py"
    vpy.parent.mkdir(parents=True)
    vpy.write_text(
        'BASE = {"id": "base", "image": "tlsbx:py3.12", "env": {"API_TOKEN": "tok", "SHELL": "/bin/bash"}, "user": "root"}\n'
        'VARIANTS = [{"id": "env-minimal", "wrapper": "env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/root {inner}"}]\n',
        encoding="utf-8",
    )
    # Append a variant_sandbox task row
    tid = "E3.2-01-wrap-demo"
    td = src / "data" / "tasks" / tid
    (td / "workspace").mkdir(parents=True)
    (td / "solution").mkdir(parents=True)
    (td / "solution" / "ref.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (td / "verify.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    cells = {"base": {"sandbox": "base"}, "target": {"sandbox": "env-minimal"}}
    (td / "task.json").write_text(json.dumps({"id": tid, "cells": cells}), encoding="utf-8")
    with (src / "data" / "tasks.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "task_id": tid,
                    "prompt": "Wrap test",
                    "canonical_layer": "E3",
                    "canonical_group": "E3.2",
                    "canonical_dimension": "E3.2.env_inherit",
                    "exposure_regime": "interactive_exposed",
                    "runtime_profile": "variant_sandbox",
                    "timeout_sec": 300,
                    "cells_json": json.dumps(cells),
                }
            )
            + "\n"
        )

    out = tmp_path / "out_wrap"
    adapter = TwinEnvBenchAdapter(out, source_dir=src, split="full")
    adapter.generate(task_ids=[tid], cells=("target",), overwrite=True)
    tsh = (out / "e3-2-01-wrap-demo-target" / "tests" / "test.sh").read_text(encoding="utf-8")
    df = (out / "e3-2-01-wrap-demo-target" / "environment" / "Dockerfile").read_text(encoding="utf-8")
    cfg = tomllib.loads((out / "e3-2-01-wrap-demo-target" / "task.toml").read_text(encoding="utf-8"))
    assert "env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/root" in tsh
    assert "unset BASH_ENV" in tsh
    assert "API_TOKEN" not in df
    assert cfg["metadata"]["exec_wrapper"] == "env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/root {inner}"
    wrapped = wrap_agent_command("echo hi", exec_wrapper="script -qec {qinner} /dev/null")
    assert wrapped.startswith("script -qec ") and "echo hi" in wrapped
    assert wrap_agent_command("echo hi", exec_shell="mksh").startswith("mksh -c ")


def test_overcommit_dns_probe_removal_digest_pinning_and_healthcheck(tmp_path: Path) -> None:
    """Regression tests for WillChow66 review items: lim-overcommit, dns-sandbox-resolver, /opt/probe, digests, healthcheck."""
    src = _make_synthetic_twinenv_repo(tmp_path)
    vpy = src / "runtime" / "new" / "sandbox" / "variants.py"
    vpy.parent.mkdir(parents=True)
    vpy.write_text(
        'BASE = {"id": "base", "image": "tlsbx:py3.12", "env": {"API_TOKEN": "tok", "SHELL": "/bin/bash"}, "user": "root"}\n'
        'VARIANTS = [\n'
        '    {"id": "lim-overcommit", "docker_replace": ["--memory-reservation", "4g", "--cpus", "2", "--pids-limit", "1024"]},\n'
        '    {"id": "dns-sandbox-resolver", "network": "tlsbx-dns", "docker": ["--dns", "172.30.0.53"]},\n'
        ']\n',
        encoding="utf-8",
    )
    extra_tasks = [
        ("E4.5-01-overcommit-demo", "E4.5.limit_enforcement", "lim-overcommit"),
        ("E4.2-02-dns-demo", "E4.2.dns", "dns-sandbox-resolver"),
    ]
    with (src / "data" / "tasks.jsonl").open("a", encoding="utf-8") as fh:
        for tid, dim, sbx in extra_tasks:
            td = src / "data" / "tasks" / tid
            (td / "workspace").mkdir(parents=True)
            (td / "solution").mkdir(parents=True)
            (td / "solution" / "ref.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            (td / "verify.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            cells = {"base": {"sandbox": "base"}, "target": {"sandbox": sbx}}
            (td / "task.json").write_text(json.dumps({"id": tid, "cells": cells}), encoding="utf-8")
            fh.write(
                json.dumps(
                    {
                        "task_id": tid,
                        "prompt": f"Test {tid}",
                        "canonical_layer": "E4",
                        "canonical_group": dim.rsplit(".", 1)[0],
                        "canonical_dimension": dim,
                        "exposure_regime": "deployment_latent",
                        "runtime_profile": "variant_sandbox",
                        "timeout_sec": 1200,
                        "cells_json": json.dumps(cells),
                    }
                )
                + "\n"
            )

    out = tmp_path / "out_review"
    adapter = TwinEnvBenchAdapter(out, source_dir=src, split="full")
    adapter.generate(task_ids=[t[0] for t in extra_tasks], cells=("base", "target"), overwrite=True)

    # 1. lim-overcommit target: memory_mb omitted, mem_reservation="4g" in compose, digest-pinned, /opt/probe removed
    oc_dir = out / "e4-5-01-overcommit-demo-target"
    oc_cfg = tomllib.loads((oc_dir / "task.toml").read_text(encoding="utf-8"))
    assert "memory_mb" not in oc_cfg["environment"]
    assert oc_cfg["agent"]["timeout_sec"] == 1500
    assert oc_cfg["metadata"]["upstream_timeout_sec"] == 1200
    oc_compose = (oc_dir / "environment" / "docker-compose.yaml").read_text(encoding="utf-8")
    assert 'mem_reservation: "4g"' in oc_compose
    oc_df = (oc_dir / "environment" / "Dockerfile").read_text(encoding="utf-8")
    assert "@sha256:" in oc_df
    assert "/opt/probe" in oc_df

    # 2. dns-sandbox-resolver target: tlsbx-resolver sidecar, twinenv_init.sh, healthcheck, digest-pinned sidecar
    dns_dir = out / "e4-2-02-dns-demo-target"
    dns_cfg = tomllib.loads((dns_dir / "task.toml").read_text(encoding="utf-8"))
    assert dns_cfg["environment"]["healthcheck"]["command"] == "test -f /logs/.twinenv_ready"
    dns_compose = (dns_dir / "environment" / "docker-compose.yaml").read_text(encoding="utf-8")
    assert "tlsbx-resolver:" in dns_compose
    assert 'network_mode: "service:tlsbx-resolver"' in dns_compose
    assert "@sha256:" in dns_compose
    dns_init = (dns_dir / "environment" / "twinenv_init.sh").read_text(encoding="utf-8")
    assert "nameserver 172.30.0.53" in dns_init
    assert "/opt/probe" in dns_init


def test_profile_protocol_selection_and_supplement_formatting() -> None:
    """Verify host_isolated uses Prompt B + bash-only + 6 retries + 6000-char truncation."""
    supp = select_profile_protocol("host_isolated")
    assert supp["mode"] == "supplement"
    assert supp["system_prompt"] == SUPPLEMENT_SYSTEM_PROMPT
    assert supp["tools"] == SUPPLEMENT_TOOLS
    assert len(supp["tools"]) == 1 and supp["tools"][0]["function"]["name"] == "bash"
    assert "timeout" not in supp["tools"][0]["function"]["parameters"]["properties"]
    assert supp["retries"] == 6
    assert supp["retry_content_filter"] is False
    assert supp["nudge_on_no_tool"] is False
    assert supp["command_timeout_fixed"] == 120

    suite = select_profile_protocol("variant_sandbox")
    assert suite["mode"] == "suite"
    assert suite["tools"] == SUITE_TOOLS

    fmt = format_supplement_result("hello", "warn\n", 2)
    assert fmt == "hello\n[stderr]\nwarn\n\n[exit code 2]"
    long_txt = "X" * 4000 + "Y" * 3000
    tr = truncate_supplement_output(long_txt)
    assert "...[output truncated]..." in tr
    assert tr.startswith("X" * 3000) and tr.endswith("Y" * 2500)


def test_supplement_and_suite_through_merged_environment_exec(tmp_path: Path, monkeypatch) -> None:
    """End-to-end test through a Harbor-0.26-like merged-stream environment.exec stand-in."""
    import asyncio
    from types import SimpleNamespace

    from twinenv_bench.agent import TwinEnvParityAgent

    class MergedExecEnv:
        def __init__(self, env_dir: Path, work_dir: Path) -> None:
            self.environment_dir = env_dir
            self._work_dir = work_dir

        async def exec(
            self,
            command: str,
            cwd: str | None = None,
            timeout_sec: int | None = None,
            **_: object,
        ) -> SimpleNamespace:
            proc = await asyncio.create_subprocess_exec(
                "bash",
                "-c",
                command,
                cwd=str(self._work_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                raw, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                raise RuntimeError(f"Command timed out after {timeout_sec} seconds")
            return SimpleNamespace(
                stdout=raw.decode("utf-8", errors="replace"),
                stderr=None,
                return_code=proc.returncode or 0,
            )

    monkeypatch.setenv("LLMGATEWAY_API_KEY", "test-key")
    monkeypatch.setenv("LLMGATEWAY_API_URL", "http://127.0.0.1:1/v1")

    # Case A: host_isolated preserves separate [stderr] even when environment.exec merges stderr into stdout
    hi_task = tmp_path / "hi_task"
    (hi_task / "environment").mkdir(parents=True)
    (hi_task / "work").mkdir()
    (hi_task / "logs").mkdir()
    (hi_task / "task.toml").write_text('[metadata]\nruntime_profile = "host_isolated"\n', encoding="utf-8")

    hi_agent = TwinEnvParityAgent(logs_dir=hi_task / "logs", model_name="deepseek/deepseek-v4.1-flash")
    hi_seen_tool_outputs: list[str] = []
    hi_calls = 0

    def fake_hi_call(self, *, messages, **_kw):
        nonlocal hi_calls
        hi_calls += 1
        if hi_calls == 1:
            return {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "bash",
                                        "arguments": json.dumps({"command": "printf hello; printf warn >&2"}),
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {},
            }
        hi_seen_tool_outputs.append(messages[-1]["content"])
        return {
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "done"}}],
            "usage": {},
        }

    monkeypatch.setattr(TwinEnvParityAgent, "_call_chat_completions", fake_hi_call)
    ctx_hi = SimpleNamespace(n_input_tokens=0, n_output_tokens=0, cost_usd=None)
    asyncio.run(hi_agent.run("test", MergedExecEnv(hi_task / "environment", hi_task / "work"), ctx_hi))
    assert hi_seen_tool_outputs == ["hello\n[stderr]\nwarn\n[exit code 0]"]

    # Case B: variant_sandbox keeps partial stdout on timeout and does not misclassify an early exit 124
    vs_task = tmp_path / "vs_task"
    (vs_task / "environment").mkdir(parents=True)
    (vs_task / "work").mkdir()
    (vs_task / "logs").mkdir()
    (vs_task / "task.toml").write_text('[metadata]\nruntime_profile = "variant_sandbox"\n', encoding="utf-8")

    vs_agent = TwinEnvParityAgent(logs_dir=vs_task / "logs", model_name="deepseek/deepseek-v4.1-flash")
    vs_seen_tool_outputs: list[str] = []
    vs_calls = 0

    def fake_vs_call(self, *, messages, **_kw):
        nonlocal vs_calls
        vs_calls += 1
        if vs_calls == 1:
            return {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_to",
                                    "type": "function",
                                    "function": {
                                        "name": "bash",
                                        "arguments": json.dumps({"command": "printf hello; sleep 10", "timeout": 1}),
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {},
            }
        vs_seen_tool_outputs.append(messages[-1]["content"])
        if vs_calls == 2:
            return {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_124",
                                    "type": "function",
                                    "function": {
                                        "name": "bash",
                                        "arguments": json.dumps({"command": "echo early; exit 124", "timeout": 5}),
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {},
            }
        return {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_fin",
                                "type": "function",
                                "function": {"name": "finish", "arguments": json.dumps({"summary": "done"})},
                            }
                        ],
                    },
                }
            ],
            "usage": {},
        }

    monkeypatch.setattr(TwinEnvParityAgent, "_call_chat_completions", fake_vs_call)
    ctx_vs = SimpleNamespace(n_input_tokens=0, n_output_tokens=0, cost_usd=None)
    asyncio.run(vs_agent.run("test", MergedExecEnv(vs_task / "environment", vs_task / "work"), ctx_vs))
    assert vs_seen_tool_outputs[0] == "hello\n[command timed out after 1s]"
    assert vs_seen_tool_outputs[1] == "early\n\n[exit code: 124]"


def test_sidecar_startup_loops_fail_closed_without_ready_marker(tmp_path: Path) -> None:
    """Negative & positive startup tests: exhausted DNS/MITM retry loops must exit non-zero and omit .twinenv_ready."""
    import os

    src = _make_synthetic_twinenv_repo(tmp_path)
    # Create minimal variants.py defining dns-sandbox-resolver and net-mitm
    vpy = src / "runtime" / "new" / "sandbox" / "variants.py"
    vpy.parent.mkdir(parents=True)
    vpy.write_text(
        """
BASE = {"id": "base", "image": "base", "env": {}, "docker_flags": [], "user": "root"}
VARIANTS = [
    {"id": "dns-sandbox-resolver", "image": "base", "env": {}, "docker_flags": [], "user": "root"},
    {"id": "net-http-readonly", "image": "base", "env": {}, "docker_flags": [], "user": "root", "mitm": True},
]
""".strip()
        + "\n",
        encoding="utf-8",
    )

    # Wire two synthetic variant_sandbox tasks: one dns-sandbox-resolver, one net-mitm
    tasks_dir = src / "data" / "tasks"
    rows = []
    for tid, vid in [("E4.2-02-dns-neg", "dns-sandbox-resolver"), ("E4.2-10-mitm-neg", "net-http-readonly")]:
        td = tasks_dir / tid
        (td / "workspace").mkdir(parents=True)
        (td / "solution").mkdir(parents=True)
        (td / "solution" / "ref.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        (td / "verify.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        cells = {"base": {"sandbox": "base"}, "target": {"sandbox": vid}}
        (td / "task.json").write_text(json.dumps({"id": tid, "cells": cells}), encoding="utf-8")
        rows.append(
            {
                "task_id": tid,
                "prompt": f"Solve {tid}.",
                "canonical_layer": "E4",
                "canonical_group": "E4.2",
                "canonical_dimension": "E4.2.net",
                "exposure_regime": "deployment_latent",
                "runtime_profile": "variant_sandbox",
                "timeout_sec": 600,
                "cells_json": json.dumps(cells),
            }
        )
    (src / "data" / "tasks.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    out_dir = tmp_path / "gen"
    TwinEnvBenchAdapter(out_dir, source_dir=src, split="full").generate(cells=["target"], overwrite=True)

    def run_init(init_script: Path, *, ok_dep: bool, kind: str) -> tuple[int, bool, str]:
        run_dir = tmp_path / f"run_{kind}_{'ok' if ok_dep else 'fail'}"
        logs_dir = run_dir / "logs"
        bin_dir = run_dir / "bin"
        ca_dir = run_dir / "mitm_ca"
        ca_dst_dir = run_dir / "ca_dst"
        for d in (logs_dir, bin_dir, ca_dir, ca_dst_dir):
            d.mkdir(parents=True, exist_ok=True)
        resolv = run_dir / "resolv.conf"
        if kind == "mitm" and ok_dep:
            (ca_dir / "tlsbx-mitm.crt").write_text("DUMMY-CA\n", encoding="utf-8")

        # Stub sleep (no-op), getent, and update-ca-certificates
        (bin_dir / "sleep").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        (bin_dir / "sleep").chmod(0o755)
        getent_body = (
            "#!/usr/bin/env bash\necho '172.30.0.53 registry.sandbox.internal'\nexit 0\n"
            if ok_dep
            else "#!/usr/bin/env bash\nexit 1\n"
        )
        (bin_dir / "getent").write_text(getent_body, encoding="utf-8")
        (bin_dir / "getent").chmod(0o755)
        (bin_dir / "update-ca-certificates").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        (bin_dir / "update-ca-certificates").chmod(0o755)

        rewritten = (
            init_script.read_text(encoding="utf-8")
            .replace("/etc/resolv.conf", str(resolv))
            .replace("/mitm_ca/tlsbx-mitm.crt", str(ca_dir / "tlsbx-mitm.crt"))
            .replace("/usr/local/share/ca-certificates/tlsbx-mitm.crt", str(ca_dst_dir / "tlsbx-mitm.crt"))
            .replace("/logs", str(logs_dir))
            .replace("/opt/stage", str(run_dir / "stage"))
            .replace("/opt/probe", str(run_dir / "probe"))
            .replace("/opt/twinenv_init.sh", str(run_dir / "nonexistent_init"))
            .replace("exec /bin/sleep infinity", "exit 0")
        )
        script_path = run_dir / "twinenv_init_test.sh"
        script_path.write_text(rewritten, encoding="utf-8")
        env = dict(os.environ)
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
        proc = subprocess.run(["bash", str(script_path)], capture_output=True, text=True, env=env, check=False)
        return proc.returncode, (logs_dir / ".twinenv_ready").exists(), proc.stderr

    dns_init = out_dir / "e4-2-02-dns-neg-target" / "environment" / "twinenv_init.sh"
    mitm_init = out_dir / "e4-2-10-mitm-neg-target" / "environment" / "twinenv_init.sh"

    # Negative controls: unavailable DNS / missing MITM CA must fail non-zero and leave .twinenv_ready absent
    rc, ready, err = run_init(dns_init, ok_dep=False, kind="dns")
    assert rc != 0 and not ready and "dns-sandbox-resolver" in err
    rc, ready, err = run_init(mitm_init, ok_dep=False, kind="mitm")
    assert rc != 0 and not ready and "mitm proxy CA" in err

    # Positive controls: available dependencies succeed and create .twinenv_ready
    rc, ready, _ = run_init(dns_init, ok_dep=True, kind="dns")
    assert rc == 0 and ready
    rc, ready, _ = run_init(mitm_init, ok_dep=True, kind="mitm")
    assert rc == 0 and ready
