"""Standard-library ThreadingHTTPServer and pure in-process JSON router."""

from __future__ import annotations

import argparse
import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from carbide_insert_query.chipbreaker_norm import GeometryValidationError
from carbide_insert_query.coating_compat_gate import CoatingGateError
from carbide_insert_query.coating_compat_gate.service import normalize_workpiece_group
from carbide_insert_query.insert_audit_log import AuditDecisionStatus
from carbide_insert_query.insert_query_lexer import LexerError
from carbide_insert_query.pipeline import CarbideQueryPipeline
from carbide_insert_query.tool_edition_vault import (
    EditionNotFoundError,
    InvalidCanaryRatioError,
    StaleEditionCommitError,
)

ROUTE_MANIFEST = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness and active dictionary version"},
    {"method": "GET", "path": "/routes", "summary": "List available JSON endpoints"},
    {"method": "POST", "path": "/api/query/rewrite", "summary": "Rewrite query, gate coatings, calibrate logits, and audit"},
    {"method": "POST", "path": "/api/geometry/normalize", "summary": "Normalize ISO 1832 insert geometry"},
    {"method": "POST", "path": "/api/coating/check", "summary": "Check brittle coating compatibility and UTC window"},
    {"method": "GET", "path": "/api/editions/state", "summary": "Read active/canary edition state and invalidation log"},
    {"method": "POST", "path": "/api/editions/publish", "summary": "Publish dictionary edition with optimistic lock"},
    {"method": "POST", "path": "/api/editions/canary", "summary": "Start or adjust canary rollout ratio"},
    {"method": "POST", "path": "/api/editions/rollback", "summary": "Roll back active edition and clear caches"},
    {"method": "GET", "path": "/api/audit/receipts", "summary": "List audit receipts and chain verification"},
    {"method": "POST", "path": "/api/audit/export", "summary": "Atomically export audit receipts JSON"},
    {"method": "POST", "path": "/api/eval/probe", "summary": "Evaluate offline MRR and NDCG@k metrics"},
]


class CarbideRouter:
    """Port-free HTTP JSON dispatcher testable directly inside unit tests."""

    def __init__(self, pipeline: CarbideQueryPipeline) -> None:
        self.pipeline = pipeline

    def dispatch(
        self,
        method: str,
        raw_path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        parsed = urlparse(raw_path)
        path = parsed.path.rstrip("/") or "/"
        query_params = parse_qs(parsed.query)
        body = payload or {}
        verb = method.upper()

        try:
            if verb == "GET" and path == "/healthz":
                state = self.pipeline.vault.get_state()
                return int(HTTPStatus.OK), {
                    "status": "ok",
                    "service": "carbide_insert_query",
                    "active_edition_id": state.active_edition_id,
                    "active_version": state.active_version,
                    "active_config_hash": state.active_config_hash,
                }

            if verb == "GET" and path == "/routes":
                return int(HTTPStatus.OK), {"routes": ROUTE_MANIFEST}

            if verb == "POST" and path == "/api/query/rewrite":
                raw_query = str(body.get("raw_query", ""))
                result = self.pipeline.process_query(
                    raw_query=raw_query,
                    cut_mode=body.get("cut_mode"),
                    workpiece_group=body.get("workpiece_group"),
                    request_id=body.get("request_id"),
                    eval_time_utc=body.get("eval_time_utc"),
                    candidate_logits=body.get("candidate_logits"),
                    use_receipt_cache=bool(body.get("use_receipt_cache", True)),
                )
                return int(HTTPStatus.OK), result

            if verb == "POST" and path == "/api/geometry/normalize":
                code = str(body.get("iso_code", ""))
                spec = self.pipeline.chipbreaker.normalize_iso_code(code)
                return int(HTTPStatus.OK), {"geometry": spec.to_dict()}

            if verb == "POST" and path == "/api/coating/check":
                state = self.pipeline.vault.get_state()
                edition = self.pipeline.vault.get_edition(state.active_edition_id)
                result = self.pipeline.coating_gate.evaluate(
                    grade=str(body.get("grade", "")),
                    cut_mode=str(body.get("cut_mode", "CONTINUOUS")),
                    eval_time=str(body.get("eval_time_utc", "2026-06-15T00:00:00Z")),
                    grade_profiles=edition.payload.get("grade_profiles", {}),
                    raw_windows=edition.payload.get("gate_windows", []),
                    config_hash=edition.config_hash,
                    workpiece_group=normalize_workpiece_group(
                        body.get("workpiece_group")
                    )
                    or None,
                )
                return int(HTTPStatus.OK), result.to_dict()

            if verb == "GET" and path == "/api/editions/state":
                return int(HTTPStatus.OK), {
                    "state": self.pipeline.vault.get_state().to_dict(),
                    "editions": [e.to_dict() for e in self.pipeline.vault.list_editions()],
                    "invalidation_log": self.pipeline.vault.list_invalidation_log(limit=20),
                }

            if verb == "POST" and path == "/api/editions/publish":
                res = self.pipeline.publish_and_invalidate(
                    edition_id=str(body["edition_id"]),
                    payload=dict(body["payload"]),
                    expected_version=int(body["expected_version"]),
                    description=str(body.get("description", "")),
                    activate=bool(body.get("activate", True)),
                )
                return int(HTTPStatus.CREATED), res

            if verb == "POST" and path == "/api/editions/canary":
                res = self.pipeline.start_canary_rollout(
                    canary_edition_id=str(body["canary_edition_id"]),
                    canary_ratio=float(body["canary_ratio"]),
                    expected_version=int(body["expected_version"]),
                )
                return int(HTTPStatus.OK), res

            if verb == "POST" and path == "/api/editions/rollback":
                res = self.pipeline.rollback_to_edition(
                    target_edition_id=str(body["target_edition_id"]),
                    expected_version=int(body["expected_version"]),
                    reason=str(body.get("reason", "API_ROLLBACK")),
                )
                return int(HTTPStatus.OK), res

            if verb == "GET" and path == "/api/audit/receipts":
                limit = int(query_params.get("limit", ["50"])[0])
                status_filter = query_params.get("status", [None])[0]
                parsed_status = (
                    AuditDecisionStatus(status_filter) if status_filter else None
                )
                receipts = self.pipeline.audit_log.list_receipts(
                    limit=limit,
                    decision_status=parsed_status,
                )
                chain = self.pipeline.audit_log.verify_chain()
                return int(HTTPStatus.OK), {
                    "chain_verification": chain.to_dict(),
                    "receipts": [r.to_dict() for r in receipts],
                }

            if verb == "POST" and path == "/api/audit/export":
                output_path = str(
                    body.get("output_path")
                    or (self.pipeline.project_root / "data" / "audit_export.json")
                )
                written = self.pipeline.audit_log.export_receipts_json(output_path)
                return int(HTTPStatus.OK), {"exported_path": str(written)}

            if verb == "POST" and path == "/api/eval/probe":
                cases = list(body.get("cases", []))
                k = body.get("k")
                report = self.pipeline.evaluate_cases(cases, k=int(k) if k is not None else None)
                return int(HTTPStatus.OK), report.to_dict()

            return int(HTTPStatus.NOT_FOUND), {"error": "NOT_FOUND", "path": path}

        except StaleEditionCommitError as exc:
            return int(HTTPStatus.CONFLICT), {"error": "STALE_VERSION", "detail": str(exc)}
        except EditionNotFoundError as exc:
            return int(HTTPStatus.NOT_FOUND), {"error": "EDITION_NOT_FOUND", "detail": str(exc)}
        except (
            LexerError,
            GeometryValidationError,
            CoatingGateError,
            InvalidCanaryRatioError,
            KeyError,
            ValueError,
        ) as exc:
            return int(HTTPStatus.BAD_REQUEST), {"error": "VALIDATION_ERROR", "detail": str(exc)}


def create_http_server(
    host: str,
    port: int,
    pipeline: CarbideQueryPipeline | None = None,
) -> ThreadingHTTPServer:
    """Instantiate a ThreadingHTTPServer backed by CarbideRouter."""
    active_pipeline = pipeline or CarbideQueryPipeline()
    router = CarbideRouter(active_pipeline)

    class RequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            status_code, resp = router.dispatch("GET", self.path)
            self._send_json(status_code, resp)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except json.JSONDecodeError as exc:
                self._send_json(
                    int(HTTPStatus.BAD_REQUEST),
                    {"error": "INVALID_JSON", "detail": str(exc)},
                )
                return
            status_code, resp = router.dispatch("POST", self.path, payload)
            self._send_json(status_code, resp)

        def log_message(self, format: str, *args: Any) -> None:
            return

    return ThreadingHTTPServer((host, port), RequestHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Carbide Insert Query HTTP API Server")
    parser.add_argument("--host", default=os.environ.get("CARBIDE_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("CARBIDE_PORT", "8000")))
    parser.add_argument("--db-path", default=os.environ.get("CARBIDE_DB_PATH"))
    args = parser.parse_args(argv)

    pipeline = CarbideQueryPipeline(db_path=args.db_path)
    server = create_http_server(args.host, args.port, pipeline=pipeline)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
