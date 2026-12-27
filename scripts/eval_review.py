"""AI review quality evaluation CLI (issue #44).

Modes:
- ``replay`` (default): deterministic offline fixtures + fixed mock responses,
  no network, safe for CI; generates a markdown/JSON report and baseline diff.
- ``live``: manual real-provider evaluation; never runs by default.  If AI is
  not configured, records "not executed" without fabricating live scores.
- ``--export-week 2026-W52``: exports a real period to ``var/review-eval/``
  (gitignored, never committed) for local inspection.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from task_center.config import ConfigError, load_config
from task_center.services import review_eval
from task_center.storage.db import Database, DatabaseError


def _load_gateway(config: Any) -> Any:
    from task_center.ai_gateway import AIGateway

    ai = getattr(config, "ai", None)
    if ai is None or not ai.usable:
        return None
    profile = ai.get_profile() if hasattr(ai, "get_profile") else None
    if profile is None:
        return None
    if profile.provider != "mock":
        available, _reason = AIGateway(ai)._profile_availability(profile)
        if not available:
            return None
    return AIGateway(ai)


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    cases_dir = Path(args.cases_dir) if args.cases_dir else None
    if args.export_week:
        try:
            config = load_config(args.config)
        except ConfigError as exc:
            raise SystemExit(f"错误: {exc}") from exc
        db = await Database.open(config)
        try:
            from task_center.services import access

            admin = await access.ensure_default_admin(db)
            case = await review_eval.export_week(
                db,
                week=args.export_week,
                owner_id=args.owner_id or admin.id,
                actor=admin,
                config=config,
            )
        finally:
            await db.close()
        out_dir = Path(args.output_dir) if args.output_dir else Path("var/review-eval")
        out_dir.mkdir(parents=True, exist_ok=True)
        case_path = out_dir / f"export-{args.export_week}.json"
        case_path.write_text(
            json.dumps(case, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return {
            "mode": "export",
            "week": args.export_week,
            "case_path": str(case_path),
            "message_count": case.get("exported", {}).get("message_count", 0),
            "summary_markdown_included": case.get("exported", {}).get(
                "summary_markdown_included", False
            ),
        }
    baseline_path = Path(args.baseline) if args.baseline else None
    baseline = review_eval.load_baseline(baseline_path)
    if args.mode == "replay":
        report = await asyncio.to_thread(
            review_eval.run_eval,
            mode="replay",
            cases_dir=cases_dir,
            baseline=baseline,
        )
    else:
        live_config: Any = None
        try:
            live_config = load_config(args.config) if args.config else load_config()
        except ConfigError:
            live_config = None
        gateway = _load_gateway(live_config) if live_config is not None else None
        report = await review_eval.run_eval_live(
            cases_dir=cases_dir,
            baseline=baseline,
            max_cost=args.max_cost,
            gateway=gateway,
            judge=bool(args.judge),
        )
        report["max_cost"] = args.max_cost
    output = Path(args.output) if args.output else Path("var/review-eval/report.md")
    review_eval.write_report(report, output)
    json_output = output.with_suffix(".json")
    json_output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    if args.write_baseline:
        review_eval.write_baseline(report, args.write_baseline)
    return {
        "report": report,
        "report_path": str(output),
        "json_path": str(json_output),
        "exit_code": review_eval.report_exit_code(report),
    }


def _print_human(result: dict[str, Any]) -> None:
    if result.get("mode") == "export":
        print(
            f"已导出 {result['week']} 到 {result['case_path']}（消息 {result['message_count']} 条，"
            f"包含静态总结: {result['summary_markdown_included']}）"
        )
        return
    report = result["report"]
    mode = "dry-run" if report["mode"] == "replay" else report["mode"]
    print(f"模式: {mode}；Prompt: {report['prompt']}")
    print(
        f"用例: {report['cases_passed']}/{report['cases_total']} 通过；"
        f"硬性门禁: {'全部通过' if report['hard_gates_all_passed'] else '存在失败'}；"
        f"成本: ${report.get('cost_usd', 0.0):.4f}；耗时: {report.get('duration_ms', 0)} ms"
    )
    for gate in review_eval.HARD_GATES:
        info = report["hard_gates"][gate]
        print(f"  - {gate}: {info['passed']}/{info['total']} ({info['rate'] * 100:.1f}%)")
    quality = report.get("quality") or {}
    for dim in review_eval.QUALITY_DIMENSIONS:
        info = quality.get(dim) or {}
        mean = info.get("mean")
        print(f"  - 质量 {dim}: {'—' if mean is None else f'{mean:.2f}'}")
    baseline = report.get("baseline")
    if isinstance(baseline, dict):
        print(f"基线对比: {'通过' if baseline.get('passed') else '存在回退'}")
        for regression in baseline.get("regressions") or []:
            print(f"  ! {regression}")
    if report["mode"] == "live" and not report.get("live_executed"):
        print(f"live 未执行: {report.get('skipped_reason') or '未配置'}")
    print(f"报告: {result['report_path']}")
    print(f"JSON: {result['json_path']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="复盘 AI 质量测评（replay 离线默认 / live 手动）")
    parser.add_argument("--mode", choices=["replay", "live"], default="replay")
    parser.add_argument("--config", help="self-loop.toml 配置文件路径")
    parser.add_argument("--cases-dir", help="fixtures 用例目录")
    parser.add_argument("--output", help="报告输出路径（默认 var/review-eval/report.md）")
    parser.add_argument(
        "--baseline", help="基线 JSON 路径（默认 tests/fixtures/review_eval/baseline.json）"
    )
    parser.add_argument("--write-baseline", help="把本次结果写入基线 JSON")
    parser.add_argument("--max-cost", type=float, help="live 模式成本上限（USD）")
    parser.add_argument("--judge", action="store_true", help="live 模式可选 rubric 评分")
    parser.add_argument("--export-week", help="导出真实周期用例到 var/review-eval/（不提交）")
    parser.add_argument("--output-dir", help="导出目录（默认 var/review-eval）")
    parser.add_argument("--owner-id", help="导出周期的 owner")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.mode == "live" and not args.export_week and not args.judge:
        pass
    try:
        result = asyncio.run(_run(args))
    except (DatabaseError, OSError, ValueError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_human(result)
    if result.get("mode") == "export":
        return 0
    return int(result.get("exit_code") or 0)


if __name__ == "__main__":
    raise SystemExit(main())
