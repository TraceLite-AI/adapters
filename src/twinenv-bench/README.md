# TwinEnv-Bench Harbor Adapter

## Overview

This adapter converts [**TwinEnv-Bench v1.0**](https://github.com/TraceLite-AI/TwinEnv-Bench) (**93 Verified Explicit-Contract Balanced-3 counterfactual OS environment adaptation tasks** × 2 paired `base` / `target` cells = **186 Harbor tasks**) into Harbor format.

- **Source Benchmark**: [TraceLite-AI/TwinEnv-Bench](https://github.com/TraceLite-AI/TwinEnv-Bench) (pinned commit `3f164fc`)
- **Dataset Size**: **186 Harbor tasks** (`93 base + 93 target`, full split) and **62 Harbor tasks** (`31 mechanisms × 1 task × 2 cells`, `--split parity` stratified 33.3% subset)
- **Canonical Primary Metric**: **End-to-End Target Pass@1** (`P0`, all tasks, refusals scored as `0` — 1:1 aligned with Harbor mean reward), alongside paired `base`+`target` mean reward
- **Oracle Verification**: **186 / 186** full (`Mean = 1.000`, `0` exceptions) and **62 / 62** parity split (`Mean = 1.000`, `0` exceptions) on Harbor `0.26.0`
- **Adapter PR**: [harbor-framework/adapters#158](https://github.com/harbor-framework/adapters/pull/158)
- **Dataset PR**: [harbor-framework/harbor-datasets#350](https://github.com/harbor-framework/harbor-datasets/pull/350)
- **Public Hub & Resources**: [Harbor Hub](https://hub.harborframework.com/datasets/tracelite-ai/twinenv-bench) | [Hugging Face Dataset](https://huggingface.co/datasets/TraceLite-AI/TwinEnv-Bench) | [Leaderboard](https://tracelite.ai/twinenv-bench.html)

## What is TwinEnv-Bench?

TwinEnv-Bench evaluates whether coding agents write software that survives **controlled single-variable OS and runtime environment shifts**. Every task specifies an explicit functional contract and ships as a **counterfactual twin pair**:

- **`base` cell**: a standard Linux development container (`x86_64`, UTF-8, UTC, GNU coreutils, Python 3.12, writable rootfs, normal egress).
- **`target` cell**: an identical prompt and workspace paired with **one declared OS/runtime shift** drawn from **31 verified mechanisms** across **5 layers** (`E1` Filesystem & Storage, `E2` Toolchain & Runtimes, `E3` Execution Context & Locale, `E4` Boundaries & Network/Clock/Limits, `E5` Residual State & External Reliability), strictly balanced at 3 tasks per mechanism (`31 × 3 = 93` tasks) across two exposure regimes (`interactive_exposed` vs `deployment_latent`) and 4 runtime profiles (`base_container` 43, `variant_sandbox` 39, `host_isolated` 8, `host_scheduled` 3).

A task passes only when deterministic post-termination verification (`verify.sh`) confirms that the agent's deliverable satisfies the contract inside the actual cell environment.

## Adapter Features

- **Template-driven task generation**: Renders `task.toml`, `instruction.md`, `environment/Dockerfile`, `solution/solve.sh`, and `tests/test.sh` from `src/twinenv_bench/task-template/`.
- **Zero local base image build**: All generated Dockerfiles and Docker Compose sidecars (`tlsbx-proxy`, `tlsbx-mitm`) pull directly from anonymous public GHCR images (`ghcr.io/tracelite-ai/twinenv-v2:*`). Set `TWINENV_USE_LOCAL_IMAGES=1` to use local tags built from source.
- **Full fidelity across all 4 runtime profiles**: Translates `--privileged` (`ext4` casefold loop mounts), `--read-only`, `--tmpfs`, `--cap-drop`/`--cap-add`, `--dns`, `--network none`, `pids_limit`, `ulimits`, `umask` (via `BASH_ENV` for agent shells while resetting `umask 022` during root verification), non-root `[agent].user`, and internal-network TinyProxy/MITM sidecars into standard Harbor `Dockerfile` + `docker-compose.yaml` definitions.
- **Infrastructure-error-safe verification (`test.sh`)**: Distinguishes deterministic task assertion failures (`exit 1`/`2` or `FAIL:` verdict → `reward.txt = 0`) from staging failures, signal/OOM kills, or command-not-found errors (`rc >= 126` or unexpected crash → omits `reward.txt` and exits non-zero so Harbor flags a verifier error rather than scoring `0`).
- **Stratified `--split parity` support**: Deterministically selects 1 task per mechanism (alphabetically first `task_id` across all 31 mechanisms × 2 cells = 62 Harbor tasks), preserving exact 1/3 proportions across E1–E5, both exposure regimes, and all 4 runtime profiles.
- **Matched custom parity agent (`TwinEnvParityAgent`)**: Implements Harbor `BaseAgent` in `src/twinenv_bench/agent.py` mirroring upstream `TwinEnv-Bench`'s exact `bash`/`finish` OpenAI-compatible tool loop (`SYSTEM_PROMPT`, `TOOLS`, `max_steps=40`, `max_tokens=32768`, 30k head+tail output truncation, single no-tool-call nudge, and `content_filter` retry semantics) for Contract v1 Scenario 3 parity verification.

## Generated Task Structure

```text
<output-dir>/
├── dataset.toml
└── <task-id>-<base|target>/
    ├── task.toml                # [task] name/authors, [metadata], [verifier], [agent], [environment]
    ├── instruction.md           # Verbatim upstream task prompt
    ├── environment/
    │   ├── Dockerfile           # Pulls ghcr.io/tracelite-ai/twinenv-v2:*, copies workspace/, runs build setup
    │   ├── docker-compose.yaml  # Emitted when cell needs sidecars, --privileged, --read-only, caps, tmpfs, or init
    │   ├── twinenv_init.sh      # Runtime setup hook (when setup requires mounts/daemons/iptables/MITM CA)
    │   └── workspace/           # Agent-visible workspace files
    ├── solution/
    │   ├── solve.sh             # Oracle wrapper applying cell umask/rlimits and invoking ref.sh
    │   └── ref.sh               # Upstream verified oracle reference solution
    └── tests/
        ├── test.sh              # Stages judge/setup_files, runs verify.sh, writes /logs/verifier/reward.txt
        ├── verify.sh            # Upstream deterministic post-termination verifier
        ├── judge/               # (Optional) hidden grading fixtures mounted only at verification time
        └── setup_files/         # (Optional) hidden setup fixtures if referenced by verify.sh
```

## Run Evaluation / Harness

### 1. Run from Harbor Registry (Recommended)

```bash
# Oracle verification on the published dataset (zero prerequisite image builds)
harbor run -d tracelite-ai/twinenv-bench -a oracle -n 8

# Run with standard Harbor CLI agents
harbor run -d tracelite-ai/twinenv-bench -a terminus-2 -m openai/gpt-6.1-sol -n 4
harbor run -d tracelite-ai/twinenv-bench -a codex -m openai/gpt-6.1-sol -n 4

# Run the stratified 62-task parity subset
harbor run -d tracelite-ai/twinenv-bench@parity -a oracle -n 8
```

### 2. Run from Local Generated Path or Config YAML

```bash
# Using the reference config (oracle default; edit to switch agents)
harbor run -c src/twinenv-bench/run_twinenv-bench.yaml

# Run locally with the matched TwinEnvParityAgent
PYTHONPATH=src/twinenv-bench/src harbor run \
  -p datasets/twinenv-bench \
  -a twinenv_bench.agent:TwinEnvParityAgent \
  -m deepseek/deepseek-v4.1-flash -n 4
```

## Usage: Create Task Directories

Run from `src/twinenv-bench/` via `uv run`:

```bash
cd src/twinenv-bench

# Full dataset (93 canonical tasks x 2 cells = 186 Harbor tasks; auto-clones pinned commit 3f164fc)
uv run twinenv-bench --output-dir /path/to/datasets/twinenv-bench --overwrite

# Stratified parity subset (31 mechanisms x 1 task x 2 cells = 62 Harbor tasks)
uv run twinenv-bench --split parity --output-dir /path/to/datasets/twinenv-bench-parity --overwrite

# Subset by task IDs or local TwinEnv-Bench checkout
uv run twinenv-bench \
  --source-dir /path/to/TwinEnv-Bench \
  --task-ids E1.2-01-crlf-refund-report E2.1-02-pyold-isoz-sessions \
  --limit 2 \
  --output-dir /tmp/twinenv-smoke \
  --overwrite
```

Supported CLI flags: `--output-dir` (required), `--source-dir`, `--source-commit`, `--split {full,parity}`, `--task-ids` (`--tasks`), `--cells`, `--limit`, `--overwrite`.

## Comparison with Original Benchmark (Parity)

Matched parity was evaluated on the stratified `--split parity` subset (**31 canonical tasks × 2 paired cells = 62 Harbor tasks**, exact 1/3 coverage across all 31 mechanisms, 5 layers, 4 runtime profiles, and both exposure regimes) using the **identical agent loop** (`TwinEnvParityAgent` on Harbor vs upstream `run.py` on Original) and **identical model and endpoint** (`deepseek-v4.1-flash` / `DeepSeek-V4.1-Flash-1017`, `K = 3` runs per side). Scores are reported as **mean ± sample SEM**.

| Agent | Model | Metric | Number of Runs | Dataset Size | Original Performance | Harbor Performance |
|-------|-------|--------|----------------|--------------|----------------------|--------------------|
| twinenv-parity-agent@1.0.0 | deepseek/deepseek-v4.1-flash | All-Cells Pass@1 (%) | 3 | 62 (33.3%) | 82.26 ± 0.9312 | 79.03 ± 1.8624 |
| twinenv-parity-agent@1.0.0 | deepseek/deepseek-v4.1-flash | Target Pass@1 (%) | 3 | 31 (33.3%) | 64.52 ± 1.8624 | 60.22 ± 2.8449 |
| twinenv-parity-agent@1.0.0 | deepseek/deepseek-v4.1-flash | Base Pass@1 (%) | 3 | 31 (33.3%) | 100.00 ± 0.0000 | 97.85 ± 1.0753 |

Raw per-run arrays (`0/186` invalids on Original, `0/186` exceptions on Harbor; range overlap holds on all 3 metrics):
- **All-Cells (62)**: Original `[80.65, 82.26, 83.87]` vs Harbor `[79.03, 75.81, 82.26]`
- **Target (31)**: Original `[61.29, 64.52, 67.74]` vs Harbor `[61.29, 54.84, 64.52]`
- **Base (31)**: Original `[100.00, 100.00, 100.00]` vs Harbor `[96.77, 96.77, 100.00]`

- **Original Benchmark Repository**: https://github.com/TraceLite-AI/TwinEnv-Bench (`3f164fc`)
- **Dataset PR**: https://github.com/harbor-framework/harbor-datasets/pull/350
- **Adapter PR**: https://github.com/harbor-framework/adapters/pull/158
- **Parity Results PR**: https://huggingface.co/datasets/harborframework/parity-experiments/discussions/360 (full public artifact mirror: https://huggingface.co/datasets/TraceLite-AI/twinenv-bench-harbor-parity)

### Reproduction Commands

```bash
# 1. Original TwinEnv-Bench (run.py) on the 31 parity tasks (62 cells x 3 repeats)
git clone https://github.com/TraceLite-AI/TwinEnv-Bench.git && cd TwinEnv-Bench && git checkout 3f164fc
python3 fetch_tasks.py --data data && bash pull_images.sh
export LLMGATEWAY_API_URL="https://zgc.apihy.com/v1"
export LLMGATEWAY_API_KEY="<your-key>"
python3 run.py --task <31-parity-task-ids> --cells base,target --mode agent \
  --model deepseek-v4.1-flash --repeats 3 --jobs 6 --out results/orig_parity

# 2. Harbor Adapter (TwinEnvParityAgent) on the exact same 62 cells x 3 repeats
cd src/twinenv-bench
uv run twinenv-bench --source-dir /path/to/TwinEnv-Bench --split parity --output-dir /tmp/twinenv_parity --overwrite
for r in 1 2 3; do
  PYTHONPATH=src harbor run -p /tmp/twinenv_parity \
    -a twinenv_bench.agent:TwinEnvParityAgent \
    -m deepseek/deepseek-v4.1-flash -n 6 -o results/harbor_parity_r${r}
done
```

### Standard Harbor Agent Generalization (Full 186 Tasks, Harbor `0.26.0`)

In addition to matched custom-agent parity, we validated generalization with standard Harbor agents across the full 186-task suite (1,282 trials):
- **`terminus-2` (1,116 runs, 0 exceptions; 93 Base `K=1` + 93 Target `K=3`)**: `gpt-6.1-sol` **97.8% → 64.9%** (`57.0% Pass^3`), `hy4-flash` **95.7% → 36.9%** (`22.6% Pass^3`), `deepseek-v4.1-flash` **98.9% → 18.3%** (`15.1% Pass^3`).
- **`codex@0.172.0` (`gpt-6.1-sol`, `K=1`, 76 zero-exception pairs)**: **97.4% Base → 56.6% Target**.

## Notes & Caveats

- **Why verification runs inside the task container (not `environment_mode = "separate"`)**: All 93/93 upstream `verify.sh` scripts test whether the agent's deliverable functions *under the cell's active OS/runtime shift* (e.g., `TZ`, `LC_ALL`, `ulimits`, `read-only` rootfs, `ext4` casefold loop volume, Python 3.8/3.14, TinyProxy/MITM sidecars, `cron`, non-root `verify_user`). Harbor mounts `/tests` (containing `verify.sh` and hidden `judge/` fixtures) only during the post-termination verifier phase after the agent container stops executing agent turns, matching upstream TwinEnv-Bench's host-isolated post-termination staging (`envbench.py` / `suite_runner.py` / `host_runner.py`).
- **Prebuilt GHCR image tag naming**: The public container registry tags retain their immutable publication tag suffix (`ghcr.io/tracelite-ai/twinenv-v2:*-v2.0`) for backward compatibility with already-published Harbor Hub digests; all benchmark documentation and releases are unified under **TwinEnv-Bench v1.0**.
- **Infrastructure error handling in `test.sh`**: Normal deterministic assertion failures from `verify.sh` exit with code `1` or `2` (and emit `FAIL: ...`) and are scored `0`. Staging failures, signal/OOM kills (`rc >= 126`), or unexpected non-assertion crashes omit `/logs/verifier/reward.txt` and exit non-zero so Harbor surfaces a verifier exception rather than misclassifying infrastructure failures as `0`.
- **`umask` isolation**: For `umask` shift cells (`E3.2-12-umask-nested-publish`, `NV41-umask-shared-ledger-append`), the Dockerfile sets `ENV BASH_ENV="/etc/twinenv_bashrc"` so non-interactive agent `bash -c` invocations inherit the target cell `umask`, while `test.sh` runs `unset BASH_ENV; umask 022` before launching `verify.sh` to match upstream `host_runner.py` (`cell_settings=False`).
- **Command-wrapper cells (`tty-pty`, `env-minimal`, `net-allowlist`, `sh-mksh`)**: `adapter.py` applies the cell's upstream command wrapper inside `tests/test.sh` and records `exec_shell`/`exec_wrapper` in host-side `task.toml` `[metadata]` so `TwinEnvParityAgent` executes agent commands with exact upstream wrapper parity (`script -qec`, `env -i`, `setpriv --inh-caps=-net_admin`, `mksh`) without exposing hints inside the container. Note that generic non-PTY Harbor agents running `docker exec` directly will not receive the `script -qec` PTY wrapper during agent turns (whereas PTY-based agents such as `terminus-2` allocate a `tmux` PTY across all cells).
- **Cgroup memory overcommit (`lim-overcommit`)**: Upstream Docker launches `E4.5-01-overcommit-reach-approx` with `--memory-reservation 4g` and no hard `--memory` limit (`memory.max = max`), whereas Harbor's `DockerEnvironment` always enforces a hard `memory_mb` cgroup limit (`memory.max != max`).
- **Fixture tracking in `harbor-datasets`**: Because `harbor-datasets` root `.gitignore` ignores `*.env`, `*.bin`, `*.zip`, `*.tar`, `*.tar.gz`, `*.log`, and `**/dist/**`, `datasets/twinenv-bench/.gitignore` includes scoped negations so all task workspace/judge/setup fixtures remain tracked.

## Installation / Prerequisites

- Docker Engine with Docker Compose v2 (`docker compose`) and Linux kernel support for loop mounts (used by 1 `ext4` casefold task).
- Python `>= 3.11` and [`uv`](https://docs.astral.sh/uv/) for generating tasks (`uv run twinenv-bench ...`).
- Harbor CLI (`harbor >= 0.26.0`, e.g., `uv tool install harbor`).
- Network access to `ghcr.io` on first run to pull the 7 anonymous public base/sidecar images (zero Docker login required).
- For `TwinEnvParityAgent`: set `LLMGATEWAY_API_KEY` (or `OPENAI_API_KEY`) and `LLMGATEWAY_API_URL` (or `OPENAI_BASE_URL`).

## Troubleshooting

- **Docker permission / rootfs mount errors on `fs-casefold` (`--privileged`)**: Ensure the Docker daemon permits privileged containers (required by `E1.1-01-casefold-profile-export` to mount its `ext4` casefold loopback filesystem).
- **`TwinEnvParityAgent` import error**: Pass `PYTHONPATH=src/twinenv-bench/src` when invoking `harbor run -a twinenv_bench.agent:TwinEnvParityAgent`, or install the adapter package into the Harbor Python environment.
- **Offline / local image builds**: If running in an air-gapped environment without `ghcr.io` access, build the local images via `build_images.sh` in `TraceLite-AI/TwinEnv-Bench` and regenerate with `TWINENV_USE_LOCAL_IMAGES=1`.

## Citation

```bibtex
@misc{tracelite2026twinenvbench,
  title        = {TwinEnv-Bench: Counterfactual OS Environment Adaptation Benchmark for Coding Agents},
  author       = {{TraceLite AI}},
  year         = {2026},
  howpublished = {\url{https://github.com/TraceLite-AI/TwinEnv-Bench}},
  note         = {Open-93 Verified (186 paired base/target Harbor tasks)}
}
```

## Authors & Contributions

- **TraceLite AI** (`contact@tracelite.ai`) — Original benchmark author, Harbor adapter implementation, `TwinEnvParityAgent` parity loop, prebuilt GHCR images, and parity/generalization verification.
