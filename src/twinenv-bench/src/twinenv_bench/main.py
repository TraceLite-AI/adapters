"""CLI entry point for generating TwinEnv-Bench Harbor tasks and dataset.toml."""

from __future__ import annotations

import argparse
from pathlib import Path

from .adapter import DEFAULT_SOURCE_COMMIT, TwinEnvBenchAdapter


def write_dataset_toml(output_dir: Path, task_dirs: list[Path], *, split: str = "full") -> None:
    suffix = " (parity subset: 31 mechanisms x 1 task x 2 cells = 62 Harbor tasks)" if split == "parity" else " (93 tasks x 2 paired base/target cells = 186 Harbor tasks)"
    lines = [
        "# Harbor dataset manifest for tracelite-ai/twinenv-bench",
        "# After publishing tasks, run `harbor sync --upgrade` to populate registry SHA-256 digests.",
        "",
        "[dataset]",
        'name = "tracelite-ai/twinenv-bench"',
        (
            'description = "TwinEnv-Bench v1.0 (Open-93 Verified): Explicit-Contract Balanced-3 '
            f"counterfactual OS environment adaptation benchmark{suffix}. Backed by prebuilt public "
            'GHCR images (ghcr.io/tracelite-ai/twinenv-v2:*). Primary metric: End-to-End Target '
            'Pass@1 (P0, refusals = 0; 1:1 aligned with Harbor mean reward). Oracle: 186/186 (1.000)."'
        ),
        'keywords = ["twinenv-bench", "environment-adaptation", "coding-agents", "counterfactual", "os-sandbox"]',
        "[[dataset.authors]]",
        'name = "TraceLite AI"',
        'email = "contact@tracelite.ai"',
        "",
    ]
    for td in sorted(task_dirs):
        lines.extend(
            [
                "[[tasks]]",
                f'name = "tracelite-ai/twinenv-bench__{td.name}"',
                'digest = "sha256:0000000000000000000000000000000000000000000000000000000000000000"',
                "",
            ]
        )
    (output_dir / "dataset.toml").write_text("\n".join(lines), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="twinenv-bench",
        description="Generate Harbor tasks for TraceLite-AI/TwinEnv-Bench v1.0",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Output directory for generated Harbor task directories and dataset.toml",
    )
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=None,
        help="Local TwinEnv-Bench repository/data directory (auto-clones pinned commit if omitted)",
    )
    parser.add_argument(
        "--source-commit",
        default=DEFAULT_SOURCE_COMMIT,
        help=f"Pinned TwinEnv-Bench commit when auto-cloning (default: {DEFAULT_SOURCE_COMMIT})",
    )
    parser.add_argument(
        "--split",
        choices=["full", "parity"],
        default="full",
        help="Dataset split: 'full' (93 tasks / 186 cells) or 'parity' (31 mechanisms / 62 cells)",
    )
    parser.add_argument(
        "--task-ids",
        "--tasks",
        dest="task_ids",
        nargs="+",
        default=None,
        help="Optional subset of canonical TwinEnv-Bench task IDs",
    )
    parser.add_argument(
        "--cells",
        default="base,target",
        help="Comma-separated cells to emit (default: base,target)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Limit number of canonical tasks converted (each emits len(cells) Harbor tasks)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        default=False,
        help="Overwrite existing task directories if present",
    )
    args = parser.parse_args()

    adapter = TwinEnvBenchAdapter(
        output_dir=args.output_dir,
        source_dir=args.source_dir,
        source_commit=args.source_commit,
        split=args.split,
    )
    try:
        cells = tuple(c.strip() for c in args.cells.split(",") if c.strip())
        generated = adapter.generate(
            task_ids=args.task_ids,
            cells=cells,
            limit=args.limit,
            overwrite=args.overwrite,
        )
        write_dataset_toml(args.output_dir, generated, split=args.split)
        print(
            f"Generated {len(generated)} TwinEnv-Bench Harbor tasks "
            f"(split={args.split}) in {args.output_dir}"
        )
    finally:
        adapter.close()


if __name__ == "__main__":
    main()
