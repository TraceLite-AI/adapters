"""Harbor adapter for TraceLite-AI/TwinEnv-Bench v1.0 (93 Verified Paired Counterfactual tasks, 186 cells)."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Any

SOURCE_REPO_URL = "https://github.com/TraceLite-AI/TwinEnv-Bench.git"
DEFAULT_SOURCE_COMMIT = "3f164fc"
TEMPLATE_DIR = Path(__file__).resolve().parent / "task-template"

# Immutable public GHCR base/sidecar image digests published by TraceLite AI.
PREBUILT_IMAGES: dict[str, str] = {
    "envbench-base:1": (
        "ghcr.io/tracelite-ai/twinenv-v2:base-v2.0"
        "@sha256:cb0b557e82d1dbdb8f577e97756672ad21bf3e22fa2f69d974c569906bc2a86b"
    ),
    "tlsbx:py3.12": (
        "ghcr.io/tracelite-ai/twinenv-v2:tlsbx-py3.12-v2.0"
        "@sha256:3b59ed1cc3694267601eff6893e77d70c530b68b7b541a470019e67c33bc4f9a"
    ),
    "tlsbx:py3.8": (
        "ghcr.io/tracelite-ai/twinenv-v2:tlsbx-py3.8-v2.0"
        "@sha256:b6e41b68c66ef7f8f0c181c9a4a7d9599f798565e8f88900b7bba2c567ad0332"
    ),
    "tlsbx:py3.14": (
        "ghcr.io/tracelite-ai/twinenv-v2:tlsbx-py3.14-v2.0"
        "@sha256:4aec2716b9cd7258a7aa8552b5f49ca62fa1513695cd631c8d7757e18c243b48"
    ),
    "tlsbx-web:py3.12": (
        "ghcr.io/tracelite-ai/twinenv-v2:web-py3.12-v2.0"
        "@sha256:2b7fbd366b346e0e889e56141a05b0e96494f1d8bd67c7402600adbeb9136f94"
    ),
    "tlsbx-mitm:1": (
        "ghcr.io/tracelite-ai/twinenv-v2:mitm-v2.0"
        "@sha256:8d21e923f98b30e387844a778f871528a769352fd245d48ec6d9f1aece75a1d1"
    ),
    "aea-supp-workspace:revised-20261112": (
        "ghcr.io/tracelite-ai/twinenv-v2:supp-v2.0"
        "@sha256:ec1e8fdfe8df17eba4954b00c8163c59921684386206e7088f150ccd019f8ea1"
    ),
}


def _resolve_image(image: str) -> str:
    if os.environ.get("TWINENV_USE_LOCAL_IMAGES", "").lower() in ("1", "true", "yes"):
        return image
    return PREBUILT_IMAGES.get(image, image)


def _quote_toml(val: str) -> str:
    return json.dumps(val, ensure_ascii=False)


def _needs_runtime_setup(setup_text: str) -> bool:
    """Detect setup scripts that require container runtime (mounts, daemons, iptables, pipes, git repos)."""
    if not setup_text:
        return False
    patterns = [
        r"\bmount\b",
        r"\blosetup\b",
        r"\biptables\b",
        r"\bnohup\b",
        r"\bservice\s+",
        r"\bcrond?\b",
        r"\bmkfifo\b",
        r"\bgit\s+(init|clone)\b",
        r"/mnt/othervol",
        r"python3\s+.*&\s*$",
        r"\bsleep\s+",
    ]
    return any(re.search(p, setup_text, re.MULTILINE) for p in patterns)


def _parse_docker_flags(flags: list[str]) -> dict[str, Any]:
    """Parse docker run flags from cell/variant config into docker-compose service fields."""
    svc: dict[str, Any] = {}
    i = 0
    while i < len(flags):
        fl = flags[i]
        if fl == "--privileged":
            svc["privileged"] = True
            i += 1
        elif fl == "--read-only":
            svc["read_only"] = True
            i += 1
        elif fl == "--tmpfs" and i + 1 < len(flags):
            svc.setdefault("tmpfs", []).append(flags[i + 1])
            i += 2
        elif fl == "--cap-drop" and i + 1 < len(flags):
            svc.setdefault("cap_drop", []).append(flags[i + 1])
            i += 2
        elif fl == "--cap-add" and i + 1 < len(flags):
            svc.setdefault("cap_add", []).append(flags[i + 1])
            i += 2
        elif fl == "--security-opt" and i + 1 < len(flags):
            svc.setdefault("security_opt", []).append(flags[i + 1])
            i += 2
        elif fl == "--dns" and i + 1 < len(flags):
            svc.setdefault("dns", []).append(flags[i + 1])
            i += 2
        elif fl == "--network" and i + 1 < len(flags):
            svc["network_mode"] = flags[i + 1]
            i += 2
        elif fl == "--pids-limit" and i + 1 < len(flags):
            val = int(flags[i + 1])
            if val < 512:
                svc["pids_limit"] = val
            i += 2
        elif fl in ("--memory", "--memory-reservation", "--memory-swap", "--cpus", "--mount"):
            i += 2
        else:
            i += 1
    return svc


def _yaml_dump_compose(svc: dict[str, Any], sidecar: str | None = None) -> str:
    """Emit a clean minimal docker-compose.yaml for Harbor without external PyYAML dependency."""
    lines = [
        "services:",
        "  main:",
        "    build:",
        "      context: .",
        "      dockerfile: Dockerfile",
        "    init: true",
    ]
    if svc.get("privileged"):
        lines.append("    privileged: true")
    if svc.get("pids_limit") is not None:
        lines.append(f"    pids_limit: {int(svc['pids_limit'])}")
    if svc.get("mem_reservation"):
        lines.append(f"    mem_reservation: {json.dumps(str(svc['mem_reservation']))}")
    if svc.get("memswap_limit"):
        lines.append(f"    memswap_limit: {json.dumps(str(svc['memswap_limit']))}")
    if svc.get("read_only"):
        lines.append("    read_only: true")
        lines.append("    volumes:")
        lines.append("      - workspace_vol:/workspace")
        lines.append("      - logs_vol:/logs")
        lines.append("      - solution_vol:/solution")
        lines.append("      - tests_vol:/tests")
        lines.append("      - stage_vol:/opt/stage")
    elif sidecar == "mitm":
        lines.append("    volumes:")
        lines.append("      - mitm_ca:/mitm_ca:ro")
    if sidecar == "dns":
        lines.append('    network_mode: "service:tlsbx-resolver"')
        lines.append("    depends_on:")
        lines.append("      tlsbx-resolver:")
        lines.append("        condition: service_started")
    elif svc.get("network_mode"):
        lines.append(f"    network_mode: {json.dumps(svc['network_mode'])}")
    if sidecar in ("proxy", "mitm"):
        lines.append("    networks:")
        lines.append("      - tlsbx_int")
        dep = "tlsbx-proxy" if sidecar == "proxy" else "tlsbx-mitm"
        lines.append("    depends_on:")
        lines.append(f"      {dep}:")
        lines.append("        condition: service_started")
    for key in ("cap_drop", "cap_add", "security_opt", "tmpfs", "dns"):
        if sidecar == "dns" and key == "dns":
            continue
        vals = svc.get(key)
        if vals:
            lines.append(f"    {key}:")
            for v in vals:
                lines.append(f"      - {json.dumps(v)}")
    if svc.get("ulimits"):
        lines.append("    ulimits:")
        for uname, uval in svc["ulimits"].items():
            lines.append(f"      {uname}:")
            lines.append(f"        soft: {int(uval)}")
            lines.append(f"        hard: {int(uval)}")
    if svc.get("command"):
        lines.append("    command:")
        for c in svc["command"]:
            lines.append(f"      - {json.dumps(c)}")

    if sidecar == "proxy":
        lines.extend(
            [
                "  tlsbx-proxy:",
                f"    image: {_resolve_image('tlsbx:py3.12')}",
                "    command:",
                '      - "sh"',
                '      - "-c"',
                '      - "printf \'Port 8888\\nListen 0.0.0.0\\nTimeout 600\\nMaxClients 100\\nAllow 0.0.0.0/0\\nConnectPort 443\\nConnectPort 80\\n\' > /tmp/tp.conf && exec tinyproxy -d -c /tmp/tp.conf"',
                "    networks:",
                "      - tlsbx_int",
                "      - egress_net",
            ]
        )
    elif sidecar == "mitm":
        lines.extend(
            [
                "  tlsbx-mitm:",
                f"    image: {_resolve_image('tlsbx-mitm:1')}",
                "    command:",
                '      - "sh"',
                '      - "-c"',
                '      - "mitmdump -q -s /addon.py --listen-port 8080 --set block_global=false & for i in $(seq 1 60); do [ -f /root/.mitmproxy/mitmproxy-ca-cert.pem ] && cp /root/.mitmproxy/mitmproxy-ca-cert.pem /mitm_ca/tlsbx-mitm.crt && break; sleep 1; done; wait"',
                "    volumes:",
                "      - mitm_ca:/mitm_ca",
                "    networks:",
                "      - tlsbx_int",
                "      - egress_net",
            ]
        )
    elif sidecar == "dns":
        lines.extend(
            [
                "  tlsbx-resolver:",
                f"    image: {_resolve_image('tlsbx:py3.12')}",
                "    cap_add:",
                "      - NET_ADMIN",
                "    command:",
                '      - "sh"',
                '      - "-c"',
                '      - "ip addr add 172.30.0.53/32 dev lo && exec dnsmasq -k --listen-address=172.30.0.53 --bind-interfaces --no-resolv --server=8.8.8.8 --address=/sandbox.internal/172.30.0.53 --log-facility=-"',
            ]
        )

    if svc.get("read_only"):
        lines.extend(
            [
                "volumes:",
                "  workspace_vol:",
                "  logs_vol:",
                "  solution_vol:",
                "  tests_vol:",
                "  stage_vol:",
            ]
        )
    elif sidecar == "mitm":
        lines.extend(["volumes:", "  mitm_ca:"])

    if sidecar in ("proxy", "mitm"):
        lines.extend(
            [
                "networks:",
                "  tlsbx_int:",
                "    internal: true",
                "  egress_net:",
            ]
        )
    return "\n".join(lines) + "\n"


def load_variant_map(variants_py: Path) -> dict[str, dict[str, Any]]:
    spec = importlib.util.spec_from_file_location("twinenv_variants", str(variants_py))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    vmap = {v["id"]: v for v in mod.VARIANTS}
    vmap["base"] = mod.BASE
    return vmap


def select_parity_task_ids(rows: list[dict[str, Any]]) -> list[str]:
    """Select the deterministic balanced-1 parity subset: 1 task per mechanism (31 tasks, 62 cells).

    Chooses the alphabetically first `task_id` in each of the 31 `canonical_dimension`
    groups, yielding exact 1/3 coverage across all 31 mechanisms and 5 environment layers
    (E1-E5), with all four runtime profiles and both exposure regimes represented.
    """
    by_mech: dict[str, list[str]] = {}
    for row in rows:
        by_mech.setdefault(row["canonical_dimension"], []).append(row["task_id"])
    return [sorted(tids)[0] for _, tids in sorted(by_mech.items())]


def fetch_source_repo(commit: str = DEFAULT_SOURCE_COMMIT) -> tuple[Path, tempfile.TemporaryDirectory[str]]:
    tmp = tempfile.TemporaryDirectory(prefix="twinenv-bench-src-")
    dst = Path(tmp.name) / "TwinEnv-Bench"
    subprocess.run(
        ["git", "clone", "--depth", "20", SOURCE_REPO_URL, str(dst)],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(dst), "checkout", commit],
        check=True,
    )
    return dst, tmp


class TwinEnvBenchAdapter:
    """Convert TwinEnv-Bench canonical tasks into Harbor tasks (2 paired cells per task)."""

    def __init__(
        self,
        output_dir: Path,
        source_dir: Path | None = None,
        *,
        source_commit: str = DEFAULT_SOURCE_COMMIT,
        split: str = "full",
        variants_py: Path | None = None,
    ) -> None:
        if split not in ("full", "parity"):
            raise ValueError(f"Unsupported split {split!r}; expected 'full' or 'parity'.")
        self._tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
        if source_dir is None:
            source_dir, self._tmp_ctx = fetch_source_repo(source_commit)
        self.source_dir = Path(source_dir).resolve()
        self.source_commit = source_commit
        self.split = split
        self.output_dir = Path(output_dir).resolve()

        self.data_dir = (
            self.source_dir / "data" if (self.source_dir / "data").is_dir() else self.source_dir
        )
        self.tasks_jsonl = self.data_dir / "tasks.jsonl"
        if not self.tasks_jsonl.is_file():
            raise FileNotFoundError(f"Expected tasks.jsonl under {self.data_dir}")

        tgz = self.data_dir / "tasks.tar.gz"
        if (self.data_dir / "tasks").is_dir():
            self.tasks_root = self.data_dir / "tasks"
        elif tgz.is_file():
            extracted_root = self.data_dir / "_tasks_tar"
            if not (extracted_root / "tasks").is_dir():
                extracted_root.mkdir(parents=True, exist_ok=True)
                with tarfile.open(tgz, "r:gz") as tf:
                    tf.extractall(extracted_root)
            self.tasks_root = extracted_root / "tasks"
        else:
            raise FileNotFoundError(f"Expected tasks/ or tasks.tar.gz under {self.data_dir}")

        vpy = variants_py or (self.source_dir / "runtime" / "new" / "sandbox" / "variants.py")
        self.vmap = load_variant_map(vpy) if vpy.is_file() else {}
        self.all_rows = [
            json.loads(line)
            for line in self.tasks_jsonl.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if self.split == "parity":
            parity_ids = set(select_parity_task_ids(self.all_rows))
            self.rows = [r for r in self.all_rows if r["task_id"] in parity_ids]
        else:
            self.rows = list(self.all_rows)

        # Load task templates from src/twinenv_bench/task-template/
        self._tpl_task_toml = (TEMPLATE_DIR / "task.toml").read_text(encoding="utf-8")
        self._tpl_instruction = (TEMPLATE_DIR / "instruction.md").read_text(encoding="utf-8")
        self._tpl_dockerfile = (TEMPLATE_DIR / "environment" / "Dockerfile").read_text(
            encoding="utf-8"
        )
        self._tpl_solve_sh = (TEMPLATE_DIR / "solution" / "solve.sh").read_text(encoding="utf-8")
        self._tpl_test_sh = (TEMPLATE_DIR / "tests" / "test.sh").read_text(encoding="utf-8")

    def close(self) -> None:
        if self._tmp_ctx is not None:
            self._tmp_ctx.cleanup()
            self._tmp_ctx = None

    def list_task_ids(self) -> list[str]:
        return [r["task_id"] for r in self.rows]

    def _harbor_id(self, task_id: str, cell: str) -> str:
        sanitized = re.sub(r"[^a-z0-9-]+", "-", task_id.lower()).strip("-")
        return f"{sanitized}-{cell}"

    def _resolve_cell_spec(self, row: dict[str, Any], cell_name: str) -> dict[str, Any]:
        cells = json.loads(row["cells_json"])
        cell = dict(cells[cell_name])
        profile = row["runtime_profile"]

        spec: dict[str, Any] = {
            "image": "envbench-base:1",
            "user": cell.get("user", "root"),
            "env": dict(cell.get("env") or {}),
            "docker_flags": list(cell.get("docker") or []),
            "variant_setup": None,
            "umask": cell.get("umask"),
            "rlimits": dict(cell.get("rlimits") or {}),
            "network_mode": cell.get("network"),
            "custom_dockerfile": cell.get("dockerfile"),
            "sandbox_id": cell.get("sandbox"),
            "sidecar_network": None,
            "mitm": False,
            "shell": None,
            "wrapper": None,
            "memory_mb": 4096,
            "mem_reservation": None,
            "memswap_limit": None,
        }

        if profile == "host_isolated":
            spec["image"] = "aea-supp-workspace:revised-20261112"
        elif profile == "variant_sandbox":
            sbx_id = cell["sandbox"]
            base_v = self.vmap["base"]
            v = self.vmap[sbx_id]
            spec["image"] = v.get("image", base_v["image"])
            spec["user"] = v.get("user", base_v.get("user", "root"))
            merged_env = dict(base_v.get("env") or {})
            merged_env.update(v.get("env") or {})
            if sbx_id in ("env-minimal", "env-pure"):
                merged_env = {}
            spec["env"] = merged_env
            spec["docker_flags"] = list(v.get("docker") or [])
            if v.get("docker_replace"):
                dr = list(v.get("docker_replace") or [])
                has_hard_mem = False
                i = 0
                while i < len(dr):
                    fl = dr[i]
                    if fl == "--memory" and i + 1 < len(dr):
                        has_hard_mem = True
                        i += 2
                    elif fl == "--memory-reservation" and i + 1 < len(dr):
                        spec["mem_reservation"] = dr[i + 1]
                        i += 2
                    elif fl == "--memory-swap" and i + 1 < len(dr):
                        spec["memswap_limit"] = dr[i + 1]
                        i += 2
                    else:
                        i += 1
                if not has_hard_mem:
                    spec["memory_mb"] = None
            spec["variant_setup"] = v.get("setup")
            spec["sidecar_network"] = v.get("network")
            spec["mitm"] = bool(v.get("mitm"))
            spec["shell"] = v.get("shell")
            spec["wrapper"] = v.get("wrapper")
            if sbx_id == "net-offline":
                spec["network_mode"] = "none"

        return spec

    def generate_cell(self, row: dict[str, Any], cell_name: str, *, overwrite: bool = True) -> Path:
        task_id = row["task_id"]
        task_dir = self.tasks_root / task_id
        task_meta = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
        harbor_id = self._harbor_id(task_id, cell_name)
        out_task = self.output_dir / harbor_id
        if out_task.exists():
            if not overwrite:
                return out_task
            shutil.rmtree(out_task)

        env_dir = out_task / "environment"
        sol_dir = out_task / "solution"
        tst_dir = out_task / "tests"
        env_dir.mkdir(parents=True)
        sol_dir.mkdir(parents=True)
        tst_dir.mkdir(parents=True)

        spec = self._resolve_cell_spec(row, cell_name)

        # 1. instruction.md (rendered from task-template/instruction.md)
        (out_task / "instruction.md").write_text(
            self._tpl_instruction.format(instruction=row["prompt"].strip()),
            encoding="utf-8",
        )

        # 2. environment/workspace + Dockerfile (rendered from task-template/environment/Dockerfile)
        ws_src = task_dir / "workspace"
        if ws_src.is_dir():
            shutil.copytree(ws_src, env_dir / "workspace", symlinks=True)
        else:
            (env_dir / "workspace").mkdir()

        setup_sh = task_dir / "setup.sh"
        setup_text = setup_sh.read_text(encoding="utf-8") if setup_sh.is_file() else ""
        variant_setup = spec["variant_setup"] or ""
        setup_files_src = task_dir / "setup_files"

        task_setup_runtime = _needs_runtime_setup(setup_text) or any(
            f == "--tmpfs" for f in spec["docker_flags"]
        )
        variant_setup_runtime = _needs_runtime_setup(variant_setup)
        sidecar = None
        if spec["sandbox_id"] == "net-proxy":
            sidecar = "proxy"
        elif spec["sandbox_id"] == "net-http-readonly":
            sidecar = "mitm"
        elif spec["sandbox_id"] == "dns-sandbox-resolver":
            sidecar = "dns"
        need_init_script = task_setup_runtime or variant_setup_runtime or (sidecar in ("mitm", "dns"))

        if setup_files_src.is_dir():
            shutil.copytree(setup_files_src, env_dir / "setup_files", symlinks=True)
        if setup_sh.is_file():
            shutil.copy2(setup_sh, env_dir / "setup.sh")

        base_image = _resolve_image(spec["image"])
        if spec["custom_dockerfile"]:
            custom_df_dir = task_dir / spec["custom_dockerfile"]
            if custom_df_dir.is_dir():
                for item in custom_df_dir.iterdir():
                    dst = env_dir / item.name
                    if item.is_dir():
                        shutil.copytree(item, dst, symlinks=True, dirs_exist_ok=True)
                    else:
                        shutil.copy2(item, dst)
                base_from_lines = "\n".join(
                    re.sub(
                        r"^(FROM\s+)(\S+)",
                        lambda m: m.group(1) + _resolve_image(m.group(2)),
                        ln,
                    )
                    for ln in (env_dir / "Dockerfile").read_text(encoding="utf-8").splitlines()
                )
            else:
                base_from_lines = f"FROM {base_image}"
        else:
            base_from_lines = f"FROM {base_image}"

        extra_df_lines: list[str] = []
        for k, v in spec["env"].items():
            extra_df_lines.append(f"ENV {k}={json.dumps(str(v))}")

        if not task_setup_runtime and setup_files_src.is_dir():
            extra_df_lines.append("COPY setup_files/ /opt/stage/setup_files/")
        if variant_setup and not variant_setup_runtime:
            extra_df_lines.append(f"RUN bash -c {json.dumps(variant_setup)}")
        if setup_sh.is_file() and not task_setup_runtime:
            extra_df_lines.append("COPY setup.sh /opt/stage/setup.sh")
            extra_df_lines.append(f"RUN CELL={cell_name} bash /opt/stage/setup.sh")
        if not task_setup_runtime:
            extra_df_lines.append(
                "RUN rm -rf /opt/stage/* /opt/stage/.[!.]* /opt/probe 2>/dev/null || true"
            )
        else:
            extra_df_lines.append("RUN rm -rf /opt/probe 2>/dev/null || true")

        if not need_init_script:
            if spec["user"] != "root":
                extra_df_lines.append(f"RUN chown -R {spec['user']} /workspace")
        else:
            if task_setup_runtime:
                if setup_files_src.is_dir():
                    extra_df_lines.append("COPY setup_files/ /opt/stage/setup_files/")
                if setup_sh.is_file():
                    extra_df_lines.append("COPY setup.sh /opt/stage/setup.sh")
            init_parts = ["#!/usr/bin/env bash", "set -e"]
            if sidecar == "dns":
                init_parts.append("printf 'nameserver 172.30.0.53\\n' > /etc/resolv.conf")
                init_parts.append("_dns_ready=0")
                init_parts.append(
                    "for i in $(seq 1 30); do "
                    "getent hosts registry.sandbox.internal 2>/dev/null | grep -q 172.30.0.53 "
                    "&& { _dns_ready=1; break; }; sleep 0.5; done"
                )
                init_parts.append(
                    '[ "$_dns_ready" -eq 1 ] || { echo "ERROR: dns-sandbox-resolver did not become ready" >&2; exit 1; }'
                )
            if task_setup_runtime and setup_sh.is_file():
                init_parts.append(f"CELL={cell_name} bash /opt/stage/setup.sh")
            if spec["user"] != "root":
                init_parts.append(f"chown -R {spec['user']} /workspace")
            if variant_setup_runtime and variant_setup:
                init_parts.append(variant_setup)
            if sidecar == "mitm":
                init_parts.append("_mitm_ca_ready=0")
                init_parts.append(
                    "for i in $(seq 1 60); do [ -f /mitm_ca/tlsbx-mitm.crt ] "
                    "&& cp /mitm_ca/tlsbx-mitm.crt /usr/local/share/ca-certificates/tlsbx-mitm.crt "
                    "&& update-ca-certificates >/dev/null 2>&1 "
                    "&& { _mitm_ca_ready=1; break; }; sleep 1; done"
                )
                init_parts.append(
                    '[ "$_mitm_ca_ready" -eq 1 ] || { echo "ERROR: mitm proxy CA did not become ready" >&2; exit 1; }'
                )
            init_parts.append(
                "rm -rf /opt/stage/* /opt/stage/.[!.]* /opt/probe /opt/twinenv_init.sh 2>/dev/null || true"
            )
            init_parts.append("mkdir -p /logs && touch /logs/.twinenv_ready")
            init_parts.append("exec /bin/sleep infinity")
            init_path = env_dir / "twinenv_init.sh"
            init_path.write_text("\n".join(init_parts) + "\n", encoding="utf-8")
            init_path.chmod(0o755)
            extra_df_lines.append("COPY twinenv_init.sh /opt/twinenv_init.sh")
            extra_df_lines.append("RUN chmod +x /opt/twinenv_init.sh")

        if spec["umask"]:
            mask = str(spec["umask"])
            extra_df_lines.append(
                f"RUN printf 'umask {mask}\\n' > /etc/twinenv_bashrc "
                f"&& echo 'umask {mask}' >> /etc/profile "
                f"&& echo 'umask {mask}' >> /etc/bash.bashrc"
            )
            extra_df_lines.append('ENV BASH_ENV="/etc/twinenv_bashrc"')

        rendered_df = self._tpl_dockerfile.format(
            base_from_lines=base_from_lines,
            extra_dockerfile_lines="\n".join(extra_df_lines),
        )
        (env_dir / "Dockerfile").write_text(rendered_df.rstrip() + "\n", encoding="utf-8")

        # 3. environment/docker-compose.yaml if needed
        svc = _parse_docker_flags(spec["docker_flags"])
        if spec.get("mem_reservation"):
            svc["mem_reservation"] = spec["mem_reservation"]
        if spec.get("memswap_limit"):
            svc["memswap_limit"] = spec["memswap_limit"]
        if spec["network_mode"] == "none":
            svc["network_mode"] = "none"
        if spec["sandbox_id"] in ("tc-toybox", "tc-busybox") and not need_init_script:
            svc["command"] = ["/bin/sleep", "infinity"]
        if need_init_script:
            svc["command"] = ["/opt/twinenv_init.sh"]

        if svc or sidecar:
            (env_dir / "docker-compose.yaml").write_text(
                _yaml_dump_compose(svc, sidecar=sidecar),
                encoding="utf-8",
            )

        # 4. solution/solve.sh (rendered from task-template/solution/solve.sh)
        ref_src = task_dir / "solution" / "ref.sh"
        shutil.copy2(ref_src, sol_dir / "ref.sh")
        (sol_dir / "ref.sh").chmod(0o755)
        sol_parts: list[str] = []
        if spec["umask"]:
            sol_parts.append(f"umask {spec['umask']}")
        if spec["rlimits"]:
            pr_args = " ".join(
                f"--{k}={int(v)}:{int(v)}" for k, v in spec["rlimits"].items()
            )
            sol_parts.append(f"prlimit {pr_args} -- bash /solution/ref.sh")
        else:
            sol_parts.append("bash /solution/ref.sh")
        solve_sh = sol_dir / "solve.sh"
        solve_sh.write_text(
            self._tpl_solve_sh.format(solve_body="\n".join(sol_parts)),
            encoding="utf-8",
        )
        solve_sh.chmod(0o755)

        # 5. tests/test.sh (rendered from task-template/tests/test.sh)
        shutil.copy2(task_dir / "verify.sh", tst_dir / "verify.sh")
        (tst_dir / "verify.sh").chmod(0o755)
        if (task_dir / "judge").is_dir():
            shutil.copytree(task_dir / "judge", tst_dir / "judge", symlinks=True)
        if setup_files_src.is_dir():
            shutil.copytree(setup_files_src, tst_dir / "setup_files", symlinks=True)

        verify_user = task_meta.get("verify_user", "root")
        raw_verify = f"CELL={cell_name} bash /tests/verify.sh"
        if spec.get("wrapper"):
            wrapped_cmd = spec["wrapper"].format(
                inner=f"bash -c {shlex.quote(raw_verify)}",
                qinner=shlex.quote(f"bash -c {shlex.quote(raw_verify)}"),
            )
            if verify_user != "root":
                verify_command = (
                    f"su -s /bin/bash {shlex.quote(verify_user)} "
                    f"-c {shlex.quote('cd /workspace && ' + wrapped_cmd)}"
                )
            else:
                verify_command = wrapped_cmd
        elif verify_user != "root":
            verify_command = (
                f"su -s /bin/bash {shlex.quote(verify_user)} "
                f"-c 'cd /workspace && {raw_verify}'"
            )
        else:
            verify_command = raw_verify

        test_sh = tst_dir / "test.sh"
        test_sh.write_text(
            self._tpl_test_sh.format(verify_command=verify_command),
            encoding="utf-8",
        )
        test_sh.chmod(0o755)

        # 6. task.toml (rendered from task-template/task.toml)
        keywords = [
            "twinenv-bench",
            "environment-adaptation",
            row["canonical_layer"].lower(),
            row["canonical_group"].lower(),
            row["exposure_regime"],
            cell_name,
        ]
        raw_timeout_sec = int(row.get("timeout_sec") or 1200)
        # Keep Harbor's outer [agent].timeout_sec slightly above the upstream turn-loop budget
        # so an in-flight final turn/command started before upstream_timeout_sec completes cleanly
        # instead of being hard-killed mid-turn; TwinEnvParityAgent enforces exact upstream_timeout_sec.
        if row["runtime_profile"] == "host_isolated":
            timeout_sec = max(raw_timeout_sec, 1800)
        else:
            timeout_sec = raw_timeout_sec + 300
        metadata_extra: list[str] = []
        if row["runtime_profile"] != "host_isolated":
            metadata_extra.append(f"upstream_timeout_sec = {raw_timeout_sec}")
        if spec.get("shell") and spec["shell"] != "bash":
            metadata_extra.append(f"exec_shell = {_quote_toml(spec['shell'])}")
        if spec.get("wrapper"):
            metadata_extra.append(f"exec_wrapper = {_quote_toml(spec['wrapper'])}")
        metadata_extra_lines = ("\n".join(metadata_extra) + "\n") if metadata_extra else ""
        agent_extra: list[str] = []
        if spec["network_mode"] == "none":
            agent_extra.append('network_mode = "no-network"')
        if spec["user"] != "root":
            agent_extra.append(f"user = {_quote_toml(spec['user'])}")
        agent_extra_lines = ("\n".join(agent_extra) + "\n") if agent_extra else ""
        memory_mb_line = (
            f"memory_mb = {int(spec['memory_mb'])}\n" if spec.get("memory_mb") is not None else ""
        )
        env_extra_lines = ""
        if need_init_script:
            env_extra_lines = (
                "\n[environment.healthcheck]\n"
                'command = "test -f /logs/.twinenv_ready"\n'
                "interval_sec = 1.0\n"
                "timeout_sec = 5.0\n"
                "start_period_sec = 90.0\n"
                "start_interval_sec = 1.0\n"
                "retries = 30\n"
            )

        rendered_toml = self._tpl_task_toml.format(
            harbor_id=harbor_id,
            keywords=json.dumps(keywords),
            source_commit=_quote_toml(self.source_commit),
            pair_id=_quote_toml(task_id),
            cell=_quote_toml(cell_name),
            canonical_layer=_quote_toml(row["canonical_layer"]),
            canonical_group=_quote_toml(row["canonical_group"]),
            canonical_dimension=_quote_toml(row["canonical_dimension"]),
            exposure_regime=_quote_toml(row["exposure_regime"]),
            runtime_profile=_quote_toml(row["runtime_profile"]),
            metadata_extra_lines=metadata_extra_lines,
            verify_timeout_sec=int(task_meta.get("verify_timeout", 300)),
            agent_timeout_sec=timeout_sec,
            agent_extra_lines=agent_extra_lines,
            memory_mb_line=memory_mb_line,
            env_extra_lines=env_extra_lines,
        )
        (out_task / "task.toml").write_text(rendered_toml.rstrip() + "\n", encoding="utf-8")
        return out_task

    def generate(
        self,
        *,
        task_ids: list[str] | None = None,
        cells: tuple[str, ...] = ("base", "target"),
        limit: int | None = None,
        overwrite: bool = True,
    ) -> list[Path]:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        selected = set(task_ids) if task_ids else None
        rows = [r for r in self.rows if not selected or r["task_id"] in selected]
        if limit is not None:
            rows = rows[:limit]
        generated: list[Path] = []
        for row in rows:
            for cell in cells:
                generated.append(self.generate_cell(row, cell, overwrite=overwrite))
        return generated
