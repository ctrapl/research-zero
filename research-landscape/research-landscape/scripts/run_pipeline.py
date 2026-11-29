#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Research Landscape V3 - 一键流水线。

三个阶段：

1) workdir：打印本次运行的临时工作目录（位于系统临时目录，不在项目目录里）
2) prepare：检索 → 去噪分层 → 生成 plan 骨架
3) render：DOI 回验 → 校验渲染 → 导出开题素材包

叙述部分（脉络、路线、术语、空白）必须由模型/用户填在 plan 骨架里，
脚本不会自动编造。

中间文件（query.json / refs.jsonl / refs_ranked.json / refs_verified.json / plan.json）
一律放在系统临时目录下的工作目录里，项目目录从始至终不出现 json；
render 成功后整个工作目录会被删除。需要复查中间结果时加 --keep-work。

用法：
    python scripts/run_pipeline.py workdir
    python scripts/run_pipeline.py prepare --spec <workdir>/query.json
    python scripts/run_pipeline.py render --report 科研方向地图.md
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent


def default_work_dir() -> Path:
    """按当前项目目录生成稳定的系统临时工作目录。

    放在系统临时目录而不是项目目录：运行期间打开项目也看不到任何 json。
    同一项目反复运行会复用同一目录，便于 render 阶段找回 prepare 的产物。
    """
    key = hashlib.sha1(str(Path.cwd().resolve()).encode("utf-8")).hexdigest()[:12]
    return Path(tempfile.gettempdir()) / f"research-landscape-work-{key}"

# 这些是中间工作文件，不是交付物。渲染成功后应当从交付目录消失。
INTERMEDIATE_NAMES = (
    "query.json",
    "refs.jsonl",
    "refs.stats.json",
    "refs_ranked.json",
    "refs_verified.json",
    "plan.json",
)


def run(cmd: list) -> int:
    if cmd and str(cmd[0]).endswith(".py"):
        cmd = [sys.executable] + cmd
    print("$ " + " ".join(str(c) for c in cmd))
    proc = subprocess.run(cmd)
    if proc.returncode != 0:
        print(f"\n步骤失败（退出码 {proc.returncode}）。上面的命令可单独重跑排错。",
              file=sys.stderr)
    return proc.returncode


def py(script: str) -> str:
    return str(SCRIPTS / script)


def load_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def resolve_work_dir(args) -> tuple[Path, bool]:
    """返回 (工作目录, 是否为脚本独占目录)。

    默认目录位于系统临时目录、由本 skill 独占，可以整个删掉；
    用户显式指定 --work-dir 时只删除已知中间文件，避免误删同目录其他内容。
    """
    if args.work_dir:
        return Path(args.work_dir), False
    return default_work_dir(), True


def cleanup_work(work: Path, whole_dir: bool) -> tuple[int, list[str]]:
    """删除中间工作文件，返回 (删除数量, 未清理的剩余文件名)。"""
    if not work.is_dir():
        return 0, []
    if whole_dir:
        removed = sum(1 for p in work.rglob("*") if p.is_file())
        shutil.rmtree(work, ignore_errors=True)
        return removed, []
    removed = 0
    for name in INTERMEDIATE_NAMES:
        target = work / name
        if target.is_file():
            target.unlink()
            removed += 1
    left = sorted(p.name for p in work.iterdir()) if work.is_dir() else []
    return removed, left


def prepare(args) -> int:
    work, _ = resolve_work_dir(args)
    work.mkdir(parents=True, exist_ok=True)
    refs_raw = work / "refs.jsonl"
    refs_ranked = work / "refs_ranked.json"
    plan = work / "plan.json"

    cmd = [py("fetch_refs.py"), "--spec", args.spec, "--out", str(refs_raw)]
    if args.profile:
        cmd += ["--profile", args.profile]
    if args.per_source:
        cmd += ["--per-source", str(args.per_source)]
    if args.recent_days:
        cmd += ["--recent-days", str(args.recent_days)]
    code = run(cmd)
    if code:
        return code

    spec = load_json(Path(args.spec), {}) or {}
    stats = load_json(refs_raw.with_suffix(".stats.json"), {}) or {}
    focus = spec.get("focus") or stats.get("focus_terms") or spec.get("core") or []
    focus_text = ",".join(focus) if isinstance(focus, list) else str(focus)

    cmd = [
        py("rank_refs.py"), "--in", str(refs_raw), "--out", str(refs_ranked),
        "--topic", args.topic, "--focus", focus_text,
        "--max-refs", str(args.max_refs),
        "--recent-days", str(args.recent_days or stats.get("recent_days") or 183),
        "--latest-limit", str(args.latest_limit),
    ]
    if args.profile:
        cmd += ["--profile", args.profile]
    code = run(cmd)
    if code:
        return code

    code = run([py("build_report.py"), "--init-plan", str(plan),
                "--refs", str(refs_ranked)])
    if code:
        return code

    print(f"\n临时工作目录：{work}（位于系统临时目录，项目目录不会出现 json）")
    print("准备完成。接下来：")
    print(f"  1. 填 {plan.name} 的 direction_card / landscape / routes / terms / gaps / why_read")
    print("     （这是临时工作文件，render 成功后连同目录一起删除）")
    print("  2. 运行 render 阶段：")
    print(f"     python scripts/run_pipeline.py render --report {args.report_name}")
    return 0


def render(args) -> int:
    work, is_default_dir = resolve_work_dir(args)
    refs_ranked = work / "refs_ranked.json"
    refs_verified = work / "refs_verified.json"
    plan = work / "plan.json"

    for path in (refs_ranked, plan):
        if not path.exists():
            print(f"缺少文件：{path}。先运行 prepare 并填好 plan.json。", file=sys.stderr)
            return 1

    if args.skip_verify:
        refs_for_render = refs_ranked
        verify_flag = []
    else:
        code = run([py("verify_doi.py"), "--in", str(refs_ranked),
                    "--out", str(refs_verified)])
        if code:
            print("DOI 回验失败。网络不可达时可加 --skip-verify，"
                  "但报告必须注明本次未回验。", file=sys.stderr)
            return code
        refs_for_render = refs_verified
        verify_flag = ["--verify"]

    cmd = [py("build_report.py"), "--plan", str(plan), "--refs", str(refs_for_render),
           "--out", args.report, "--bib", args.bib] + verify_flag
    code = run(cmd)
    if code:
        return code

    if args.proposal_dir:
        code = run([py("export_proposal.py"), "--plan", str(plan),
                    "--refs", str(refs_for_render), "--report", args.report,
                    "--out-dir", args.proposal_dir])
        if code:
            return code

    print("\n交付物（只含 Markdown 与 BibTeX）：")
    print(f"  - {args.report}")
    print(f"  - {args.bib}")
    if args.proposal_dir:
        print(f"  - {args.proposal_dir}/（开题素材包，均为 .md）")

    if args.keep_work:
        print(f"\n中间工作文件已保留：{work}（--keep-work）")
        print("交付或打包时不要把这些 .json/.jsonl 一起带出去。")
    else:
        removed, left = cleanup_work(work, whole_dir=is_default_dir)
        if removed:
            print(f"\n已清理中间工作文件 {removed} 个：{work}")
        if left:
            print(f"注意：{work} 下仍有非中间文件未清理：{', '.join(left)}")
        print("本次没有输出任何 .json/.jsonl 交付文件。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="科研方向地图一键流水线")
    sub = parser.add_subparsers(dest="stage", required=True)

    sub.add_parser("workdir", help="打印临时工作目录（系统临时目录，不落在项目里）")

    p1 = sub.add_parser("prepare", help="检索 + 分层 + 生成 plan 骨架")
    p1.add_argument("--spec", required=True,
                    help="检索式 JSON（必填，放在 workdir 打印的目录里）")
    p1.add_argument("--work-dir", default=None,
                    help="自定义临时工作目录（默认在系统临时目录下自动生成）")
    p1.add_argument("--profile", default="", help="general / cs / medicine")
    p1.add_argument("--topic", default="", help="研究问题")
    p1.add_argument("--max-refs", type=int, default=25)
    p1.add_argument("--latest-limit", type=int, default=10)
    p1.add_argument("--per-source", type=int, default=0)
    p1.add_argument("--recent-days", type=int, default=0)
    p1.add_argument("--report-name", default="科研方向地图.md")

    p2 = sub.add_parser("render", help="回验 + 渲染 + 导出素材，并清理中间文件")
    p2.add_argument("--work-dir", default=None,
                    help="自定义临时工作目录（默认在系统临时目录下自动生成）")
    p2.add_argument("--report", default="科研方向地图.md")
    p2.add_argument("--bib", default="参考文献.bib")
    p2.add_argument("--proposal-dir", default="开题素材")
    p2.add_argument("--skip-verify", action="store_true",
                    help="Crossref 不可达时跳过回验（报告中会标注）")
    p2.add_argument("--keep-work", action="store_true",
                    help="保留临时工作目录里的中间 json（默认渲染成功后删除）")

    args = parser.parse_args()
    if args.stage == "workdir":
        work = default_work_dir()
        work.mkdir(parents=True, exist_ok=True)
        print(work)
        return 0
    return prepare(args) if args.stage == "prepare" else render(args)


if __name__ == "__main__":
    raise SystemExit(main())