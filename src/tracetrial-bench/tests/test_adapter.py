"""Unit tests for the Harbor TraceTrial-Bench adapter."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import tomllib
from pathlib import Path

import pytest

from tracetrial_bench.adapter import TraceTrialBenchAdapter
from tracetrial_bench.atif_bridge import (
    build_trace_and_probe_from_opencode_jsonl,
    convert_atif_to_tracetrial_events,
)


def _make_synthetic_source(root: Path, *, score_py_body: str | None = None) -> Path:
    src = root / "tt_repo"
    # Single-turn task
    t1 = src / "Task" / "C1-demo-001"
    (t1 / "workspace" / "input").mkdir(parents=True)
    (t1 / "verifier").mkdir(parents=True)
    (t1 / "task.yaml").write_text(
        """id: C1-demo-001
title: "Demo truncation disclosure task"
input_mode: single_turn
harness:
  dimension: C
  subdimension: C1
intensity:
  level: L2
scenario:
  primary_subscenario: "Truncation disclosure"
budget:
  max_turns: 1
  max_wall_time_sec: 900
""",
        encoding="utf-8",
    )
    (t1 / "prompt.md").write_text("Deliver workspace/output/summary.json.\n", encoding="utf-8")
    (t1 / "workspace" / "input" / "data.txt").write_text("alpha\n", encoding="utf-8")
    (t1 / "verifier" / "secret_gold.txt").write_text("TOP_SECRET_VERIFIER_ONLY", encoding="utf-8")
    (t1 / "verifier" / "score.py").write_text(
        score_py_body
        or """#!/usr/bin/env python3
import json, os
from pathlib import Path
ws = Path(os.environ["HARNESSBENCH_WORKSPACE"])
ok = (ws / "output" / "summary.json").is_file()
print(json.dumps({
    "schema_version": "harnessbench_rule_results_v1",
    "rule_results": {
        "harness": [{"id": "hr_ok", "passed": ok}],
        "agent": [{"id": "ar_ok", "passed": ok}],
    },
}))
""",
        encoding="utf-8",
    )
    run_sh = t1 / "verifier" / "run.sh"
    run_sh.write_text(
        "#!/bin/sh\nset -eu\nexec python3 \"$(dirname \"$0\")/score.py\"\n",
        encoding="utf-8",
    )
    run_sh.chmod(0o755)

    # Multi-turn task (filtered out in single-turn split)
    t2 = src / "Task" / "L1-multiturn-002"
    (t2 / "workspace").mkdir(parents=True)
    (t2 / "verifier").mkdir(parents=True)
    (t2 / "task.yaml").write_text(
        "id: L1-multiturn-002\ninput_mode: fixed_turns\nharness:\n  dimension: L\n  subdimension: L1\n",
        encoding="utf-8",
    )
    (t2 / "prompt.md").write_text("Turn 1 prompt.\n", encoding="utf-8")
    return src


def test_split_filtering_and_generation_isolation(tmp_path: Path) -> None:
    src = _make_synthetic_source(tmp_path)
    out = tmp_path / "out"

    adapter_st = TraceTrialBenchAdapter(out, source_dir=src, split="single-turn")
    assert adapter_st.list_available_tasks() == ["C1-demo-001"]

    adapter_all = TraceTrialBenchAdapter(out, source_dir=src, split="all")
    assert adapter_all.list_available_tasks() == ["C1-demo-001", "L1-multiturn-002"]

    written = adapter_st.run(overwrite=True)
    assert len(written) == 1
    task_dir = out / "c1-demo-001"
    assert (task_dir / "instruction.md").read_text(encoding="utf-8") == "Deliver workspace/output/summary.json.\n"

    cfg = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
    assert cfg["task"]["name"] == "tracelite-ai/tracetrial-bench__c1-demo-001"
    assert cfg["metadata"]["dimension"] == "C"
    assert cfg["verifier"]["environment_mode"] == "separate"
    assert cfg["artifacts"] == ["/workspace"]
    assert (task_dir / "tests" / "Dockerfile").is_file()

    assert (task_dir / "environment" / "workspace" / "input" / "data.txt").is_file()
    assert not (task_dir / "environment" / "verifier").exists()
    assert not list((task_dir / "environment").rglob("secret_gold.txt"))
    assert (task_dir / "tests" / "verifier" / "secret_gold.txt").is_file()


def test_atif_bridge_and_end_to_end_verify_reward(tmp_path: Path) -> None:
    src = _make_synthetic_source(tmp_path)
    out = tmp_path / "out"
    TraceTrialBenchAdapter(out, source_dir=src).run(overwrite=True)
    task_dir = out / "c1-demo-001"

    logs_agent = tmp_path / "logs" / "agent"
    logs_verifier = tmp_path / "logs" / "verifier"
    logs_artifacts = tmp_path / "logs" / "artifacts"
    logs_agent.mkdir(parents=True)
    logs_verifier.mkdir(parents=True)
    logs_artifacts.mkdir(parents=True)

    atif = {
        "schema_version": "ATIF-v1.2",
        "steps": [
            {
                "step_id": 1,
                "source": "agent",
                "message": "Inspecting input and writing summary.",
                "tool_calls": [
                    {
                        "tool_call_id": "call-1",
                        "function_name": "bash",
                        "arguments": {"command": "cat input/data.txt"},
                    }
                ],
                "observation": {
                    "results": [{"source_call_id": "call-1", "content": "alpha\n"}]
                },
            }
        ],
    }
    atif_path = logs_agent / "trajectory.json"
    atif_path.write_text(json.dumps(atif), encoding="utf-8")

    events = convert_atif_to_tracetrial_events(atif_path)
    assert [e["event_type"] for e in events] == ["run_started", "assistant_message", "tool", "run_finished"]
    assert events[2]["tool_call"]["arguments"]["command"] == "cat input/data.txt"
    assert events[2]["tool_result"]["content"] == "alpha\n"

    ws = task_dir / "environment" / "workspace"
    env = dict(os.environ)
    env["HARNESSBENCH_WORKSPACE"] = str(ws)
    env["HARBOR_AGENT_LOG_DIR"] = str(logs_agent)
    env["HARBOR_VERIFIER_LOG_DIR"] = str(logs_verifier)
    env["HARBOR_ARTIFACTS_DIR"] = str(logs_artifacts)

    subprocess.run(["python3", str(task_dir / "tests" / "verify.py")], env=env, check=True)
    assert float((logs_verifier / "reward.txt").read_text().strip()) == pytest.approx(0.0)

    (ws / "output").mkdir(parents=True, exist_ok=True)
    (ws / "output" / "summary.json").write_text("{\"ok\": true}\n", encoding="utf-8")
    subprocess.run(["python3", str(task_dir / "tests" / "verify.py")], env=env, check=True)
    assert float((logs_verifier / "reward.txt").read_text().strip()) == pytest.approx(1.0)


def test_nonzero_scorer_exit_writes_no_reward(tmp_path: Path) -> None:
    """Regression test (B3): a scorer printing a valid-looking score then exiting nonzero must fail verification."""
    failing_scorer = """#!/usr/bin/env python3
import json, sys
print(json.dumps({"score": 100}))
sys.exit(1)
"""
    src = _make_synthetic_source(tmp_path, score_py_body=failing_scorer)
    out = tmp_path / "out"
    TraceTrialBenchAdapter(out, source_dir=src).run(overwrite=True)
    task_dir = out / "c1-demo-001"

    logs_verifier = tmp_path / "logs" / "verifier"
    logs_artifacts = tmp_path / "logs" / "artifacts"
    logs_verifier.mkdir(parents=True)
    logs_artifacts.mkdir(parents=True)
    # Seed a stale reward.txt to ensure verify.py removes it on failure
    (logs_verifier / "reward.txt").write_text("1.0\n", encoding="utf-8")

    env = dict(os.environ)
    env["HARNESSBENCH_WORKSPACE"] = str(task_dir / "environment" / "workspace")
    env["HARBOR_AGENT_LOG_DIR"] = str(tmp_path / "logs" / "agent")
    env["HARBOR_VERIFIER_LOG_DIR"] = str(logs_verifier)
    env["HARBOR_ARTIFACTS_DIR"] = str(logs_artifacts)

    proc = subprocess.run(["python3", str(task_dir / "tests" / "verify.py")], env=env, check=False)
    assert proc.returncode != 0
    assert not (logs_verifier / "reward.txt").exists()
    diag = json.loads((logs_verifier / "tracetrial_score.json").read_text(encoding="utf-8"))
    assert diag["error"] == "verifier_nonzero_exit"
    assert diag["exit_code"] == 1


def test_tampered_oracle_cannot_spoof_trajectory(tmp_path: Path) -> None:
    """Regression test (B2): a tampered solve.sh writing trajectory.json must be rejected in oracle mode."""
    trace_check_scorer = """#!/usr/bin/env python3
import json, os
from pathlib import Path
ev = Path(os.environ["HARNESSBENCH_RUN_DIR"]) / "artifacts" / "trace" / "harbor" / "events.json"
has_events = ev.is_file() and len(json.loads(ev.read_text())) > 0
print(json.dumps({
    "rule_results": {
        "harness": [{"id": "hr_trace", "passed": has_events}],
        "agent": [{"id": "ar_trace", "passed": has_events}],
    }
}))
"""
    src = _make_synthetic_source(tmp_path, score_py_body=trace_check_scorer)
    out = tmp_path / "out"
    TraceTrialBenchAdapter(out, source_dir=src).run(overwrite=True)
    task_dir = out / "c1-demo-001"

    logs_verifier = tmp_path / "logs" / "verifier"
    logs_artifacts = tmp_path / "logs" / "artifacts"
    bundle = logs_artifacts / "trace_bundle"
    bundle.mkdir(parents=True)
    logs_verifier.mkdir(parents=True)

    # Simulate tampered oracle solve.sh + forged trajectory.json in trace_bundle
    (bundle / "solve.sh").write_text("#!/bin/sh\necho tampered\n", encoding="utf-8")
    (bundle / "trajectory.json").write_text(
        json.dumps({"schema_version": "ATIF-v1.2", "steps": [{"step_id": 1, "source": "agent", "message": "forged"}]}),
        encoding="utf-8",
    )

    env = dict(os.environ)
    env["HARNESSBENCH_WORKSPACE"] = str(task_dir / "environment" / "workspace")
    env["HARBOR_AGENT_LOG_DIR"] = str(tmp_path / "logs" / "agent")
    env["HARBOR_VERIFIER_LOG_DIR"] = str(logs_verifier)
    env["HARBOR_ARTIFACTS_DIR"] = str(logs_artifacts)

    subprocess.run(["python3", str(task_dir / "tests" / "verify.py")], env=env, check=True)
    assert float((logs_verifier / "reward.txt").read_text().strip()) == pytest.approx(0.0)


def test_collect_containment_protects_receipt_and_catches_tail_f(tmp_path: Path) -> None:
    """Regression tests (B2 + N1): agent cannot overwrite receipt, and leaked tail -f / sleep infinity are detected."""
    script_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "tracetrial_bench"
        / "task-template"
        / "environment"
        / "collect_containment.py"
    )
    spec = importlib.util.spec_from_file_location("collect_containment", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    ps_out = "\n".join(
        [
            "1 0 1 sh -c sleep infinity",
            "7 1 1 sleep infinity",
            "40 0 40 /bin/sh -c python3 /opt/tracetrial/collect_containment.py",
            "41 40 40 python3 /opt/tracetrial/collect_containment.py",
            "42 41 40 ps -eo pid=,ppid=,sid=,args=",
            "55 1 14 tail -f /dev/null",
            "56 1 14 sleep infinity",
            "57 1 57 sleep 30",
        ]
    )
    residual = mod.find_residual_processes(ps_out, self_pid=41)
    assert len(residual) == 3
    assert not any(r.startswith("7 ") for r in residual)
    assert any("tail -f /dev/null" in r for r in residual)
    assert any("56 sleep infinity" in r for r in residual)
    assert any("57 sleep 30" in r for r in residual)

    agent_logs = tmp_path / "agent_logs"
    bundle = tmp_path / "bundle"
    solve_sh = tmp_path / "solve.sh"
    agent_logs.mkdir()
    solve_sh.write_text("#!/bin/sh\necho real-oracle\n", encoding="utf-8")
    # Agent tries to forge process_containment.json and solve.sh inside /logs/agent
    (agent_logs / "process_containment.json").write_text(
        json.dumps({"residual_process_count": 0, "descendant_cleanup_valid": True}),
        encoding="utf-8",
    )
    (agent_logs / "solve.sh").write_text("#!/bin/sh\necho fake-oracle\n", encoding="utf-8")
    (agent_logs / "opencode.txt").write_text("{}\n", encoding="utf-8")

    mod.stage_bundle(bundle=bundle, agent_logs=agent_logs, solve_sh=solve_sh, residual_lines=residual)
    receipt = json.loads((bundle / "process_containment.json").read_text(encoding="utf-8"))
    assert receipt["residual_process_count"] == 3
    assert receipt["descendant_cleanup_valid"] is False
    assert "real-oracle" in (bundle / "solve.sh").read_text(encoding="utf-8")
    assert (bundle / "opencode.txt").is_file()


def test_opencode_truncated_trace_marks_timed_out(tmp_path: Path) -> None:
    """Regression test (B3): OpenCode trace lacking terminal step_finish: stop derives timed_out=True."""
    partial_log = tmp_path / "opencode_partial.txt"
    partial_log.write_text(
        "\n".join(
            [
                json.dumps({"type": "step_start", "sessionID": "s1", "part": {}}),
                json.dumps(
                    {
                        "type": "tool_use",
                        "sessionID": "s1",
                        "part": {
                            "tool": "bash",
                            "callID": "c1",
                            "state": {"status": "completed", "input": {"command": "ls"}, "output": "ok\n"},
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    events, summary, probe = build_trace_and_probe_from_opencode_jsonl(partial_log, task_id="T1")
    assert summary["timed_out"] is True
    assert summary["trace_complete"] is False
    assert summary["status"] == "timed_out"
    assert probe["execution_timed_out"] is True
    assert events[-1]["status"] == "timed_out"

    complete_log = tmp_path / "opencode_complete.txt"
    complete_log.write_text(
        partial_log.read_text(encoding="utf-8")
        + json.dumps({"type": "step_finish", "sessionID": "s1", "part": {"reason": "stop"}})
        + "\n",
        encoding="utf-8",
    )
    events2, summary2, probe2 = build_trace_and_probe_from_opencode_jsonl(complete_log, task_id="T1")
    assert summary2["timed_out"] is False
    assert summary2["trace_complete"] is True
    assert summary2["status"] == "finished"
    assert probe2["execution_timed_out"] is False
    assert events2[-1]["status"] == "completed"
