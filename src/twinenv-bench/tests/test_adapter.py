"""Unit and regression tests for the Harbor TwinEnv-Bench adapter."""

from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path

from twinenv_bench.adapter import TwinEnvBenchAdapter, select_parity_task_ids
from twinenv_bench.agent import strip_provider_prefix, truncate_output, wrap_agent_command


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

