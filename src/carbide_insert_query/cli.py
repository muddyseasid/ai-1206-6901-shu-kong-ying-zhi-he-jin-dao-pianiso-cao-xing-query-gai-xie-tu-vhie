"""Command-line interface for carbide insert query rewriting, edition rollout, and evaluation."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from carbide_insert_query.pipeline import CarbideQueryPipeline


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="carbide-insert-query",
        description="CNC carbide insert ISO chipbreaker query rewrite and dictionary versioning CLI",
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="Optional SQLite WAL database path override",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("demo", help="Run standard query rewrite, edition publish, and eval demo")
    subparsers.add_parser("degraded", help="Run dirty-input, brittle-block, OOD, and conflict suite")

    rw = subparsers.add_parser("rewrite", help="Rewrite and gate a single carbide insert query")
    rw.add_argument("--query", required=True, help="Raw shop-floor query string")
    rw.add_argument("--cut-mode", default=None, help="Cutting impact mode (CONTINUOUS / INTERRUPTED)")
    rw.add_argument("--workpiece", default=None, help="ISO workpiece group (ISO-P / ISO-M / ISO-K)")
    rw.add_argument("--at", default=None, help="Evaluation ISO-8601 timestamp with timezone")
    rw.add_argument("--request-id", default=None, help="Optional request ID for canary routing")

    ed = subparsers.add_parser("edition", help="Inspect or manage coating dictionary editions")
    ed_sub = ed.add_subparsers(dest="edition_action", required=True)
    ed_sub.add_parser("status", help="Show active/canary edition state and invalidation log")

    ed_pub = ed_sub.add_parser("publish", help="Publish a new dictionary edition JSON file")
    ed_pub.add_argument("--edition-id", required=True)
    ed_pub.add_argument("--payload-file", required=True)
    ed_pub.add_argument("--expected-version", type=int, required=True)
    ed_pub.add_argument("--description", default="")

    ed_can = ed_sub.add_parser("canary", help="Set canary rollout edition and traffic ratio")
    ed_can.add_argument("--edition-id", required=True)
    ed_can.add_argument("--ratio", type=float, required=True)
    ed_can.add_argument("--expected-version", type=int, required=True)

    ed_rb = ed_sub.add_parser("rollback", help="Roll back active dictionary edition")
    ed_rb.add_argument("--target-edition-id", required=True)
    ed_rb.add_argument("--expected-version", type=int, required=True)
    ed_rb.add_argument("--reason", default="CLI_ROLLBACK")

    ev = subparsers.add_parser("eval", help="Run offline MRR / NDCG@k probe on an eval JSON file")
    ev.add_argument("--file", default=None, help="Path to evaluation JSON file")
    ev.add_argument("--k", type=int, default=5, help="Ranking cutoff k")

    au = subparsers.add_parser("audit", help="Verify audit hash chain or export atomic JSON bundle")
    au.add_argument("--verify", action="store_true", help="Verify SHA-256 chain integrity")
    au.add_argument("--export", default=None, help="Output JSON path for atomic export")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command in {"demo", "degraded"} and args.db_path is None:
        with tempfile.TemporaryDirectory(prefix="carbide_cli_") as tmp_dir:
            pipeline = CarbideQueryPipeline(db_path=Path(tmp_dir) / "demo.sqlite3")
            if args.command == "demo":
                _print_json(pipeline.run_demo_suite())
            else:
                _print_json(pipeline.run_degraded_suite())
        return 0

    pipeline = CarbideQueryPipeline(db_path=args.db_path)

    if args.command == "demo":
        _print_json(pipeline.run_demo_suite())
        return 0

    if args.command == "degraded":
        _print_json(pipeline.run_degraded_suite())
        return 0

    if args.command == "rewrite":
        result = pipeline.process_query(
            raw_query=args.query,
            cut_mode=args.cut_mode,
            workpiece_group=args.workpiece,
            request_id=args.request_id,
            eval_time_utc=args.at,
        )
        _print_json(result)
        return 0

    if args.command == "edition":
        if args.edition_action == "status":
            _print_json(
                {
                    "state": pipeline.vault.get_state().to_dict(),
                    "editions": [e.to_dict() for e in pipeline.vault.list_editions()],
                    "invalidation_log": pipeline.vault.list_invalidation_log(limit=20),
                }
            )
            return 0
        if args.edition_action == "publish":
            raw_payload = json.loads(Path(args.payload_file).read_text(encoding="utf-8"))
            payload = raw_payload.get("cyclic_edition", raw_payload)
            _print_json(
                pipeline.publish_and_invalidate(
                    edition_id=args.edition_id,
                    payload=payload,
                    expected_version=args.expected_version,
                    description=args.description,
                )
            )
            return 0
        if args.edition_action == "canary":
            _print_json(
                pipeline.start_canary_rollout(
                    canary_edition_id=args.edition_id,
                    canary_ratio=args.ratio,
                    expected_version=args.expected_version,
                )
            )
            return 0
        if args.edition_action == "rollback":
            _print_json(
                pipeline.rollback_to_edition(
                    target_edition_id=args.target_edition_id,
                    expected_version=args.expected_version,
                    reason=args.reason,
                )
            )
            return 0

    if args.command == "eval":
        eval_file = Path(args.file) if args.file else (pipeline.project_root / "sample_data" / "eval_queries_mixed.json")
        doc = json.loads(eval_file.read_text(encoding="utf-8"))
        cases = doc.get("mixed_cases") or doc.get("cases") or []
        report = pipeline.evaluate_cases(cases, k=args.k)
        _print_json(report.to_dict())
        return 0

    if args.command == "audit":
        if args.export:
            dest = pipeline.audit_log.export_receipts_json(args.export)
            _print_json({"exported_path": str(dest)})
            return 0
        report = pipeline.audit_log.verify_chain()
        _print_json(report.to_dict())
        return 0 if report.valid else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
