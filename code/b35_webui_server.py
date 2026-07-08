from __future__ import annotations

import argparse
import json
import mimetypes
import re
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingTCPServer
from time import perf_counter
from urllib.parse import parse_qs, unquote, urlparse

try:
    import jieba as _jieba  # noqa: F401
except ImportError:
    import types

    def _fallback_lcut(text: str) -> list[str]:
        return re.findall(r"[A-Za-z0-9_.-]+|[\u4e00-\u9fff]{1,4}", text or "")

    sys.modules["jieba"] = types.SimpleNamespace(lcut=_fallback_lcut)

from b3_tool_layer import execute_tool_calls, get_tools_schema
from b5_memory import load_memory, save_memory, search_memory_topk, search_memory_vector_topk
from common.io_utils import append_jsonl, read_json, write_json
from common.logging_utils import now_iso


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CODE_ROOT = PROJECT_ROOT / "code"
WEB_ROOT = PROJECT_ROOT / "webui_b35"
OUTPUT_DIR = PROJECT_ROOT / "outputs" / "B35_webui"
MAX_BODY_BYTES = 2_000_000


DEMO_META = [
    {
        "id": "b3_schema_config",
        "module": "B3",
        "category": "基础",
        "label": "生成 tools_schema",
        "description": "读取 tools.yaml 和 toolset，生成给 B4/LLM 使用的工具说明。",
    },
    {
        "id": "b3_schema_merged",
        "module": "B3",
        "category": "进阶",
        "label": "函数签名合并 schema",
        "description": "以 Python 函数签名为准，并合并 tools.yaml 的描述信息。",
    },
    {
        "id": "b3_schema_inferred",
        "module": "B3",
        "category": "进阶",
        "label": "函数签名推断 schema",
        "description": "直接从 Python Skill 函数签名和类型注解推断工具参数。",
    },
    {
        "id": "b3_execute_basic",
        "module": "B3",
        "category": "基础",
        "label": "执行 tool_calls",
        "description": "校验工具名和参数，调用 B2 Skill，生成 ToolMessage。",
    },
    {
        "id": "b3_recovery",
        "module": "B3",
        "category": "进阶",
        "label": "可恢复错误修复",
        "description": "自动修复工具名空格、JSON 字符串参数、字符串数字/布尔值。",
    },
    {
        "id": "b3_cache",
        "module": "B3",
        "category": "进阶",
        "label": "tool_call 缓存",
        "description": "相同 name + args 的工具调用复用历史结果。",
    },
    {
        "id": "b5_load",
        "module": "B5",
        "category": "基础",
        "label": "加载指定 memory",
        "description": "按 memory_id 与全局记忆开关加载 memory 文档，限制最大长度。",
    },
    {
        "id": "b5_keyword",
        "module": "B5",
        "category": "进阶",
        "label": "关键词 Top-K 检索",
        "description": "从 query 提取关键词并排序返回最相关 memory。",
    },
    {
        "id": "b5_vector",
        "module": "B5",
        "category": "进阶",
        "label": "向量 Top-K 检索",
        "description": "使用本地 fastembed 中文向量模型按语义相似度召回 memory。",
    },
    {
        "id": "b5_compress_llm",
        "module": "B5",
        "category": "进阶",
        "label": "LLM 摘要压缩",
        "description": "保存长对话 memory 时调用本地模型生成结构化摘要并写入压缩报告。",
    },
    {
        "id": "b5_save",
        "module": "B5",
        "category": "基础",
        "label": "保存对话 memory",
        "description": "把 messages、trace 和 final_answer 保存为对话记忆并更新索引。",
    },
]

SAMPLES = {
    "b3_schema_config": {
        "module": "B3",
        "operation": "export_schema",
        "tools_config": "../configs/tools.yaml",
        "toolset": "extended_tools",
        "schema_source": "config",
    },
    "b3_schema_merged": {
        "module": "B3",
        "operation": "export_schema",
        "tools_config": "../configs/tools.yaml",
        "toolset": "basic_tools",
        "schema_source": "merged",
    },
    "b3_schema_inferred": {
        "module": "B3",
        "operation": "export_schema",
        "tools_config": "../configs/tools.yaml",
        "toolset": "basic_tools",
        "schema_source": "inferred",
    },
    "b3_execute_basic": {
        "module": "B3",
        "operation": "execute_tool_calls",
        "tools_config": "../configs/tools.yaml",
        "toolset": "basic_tools",
        "enable_recovery": True,
        "enable_cache": True,
        "tool_calls": [
            {"id": "call_calc_001", "name": "calculator", "args": {"expression": "23 * 17 + 9"}},
            {"id": "call_table_001", "name": "table_analyzer", "args": {"path": "tables/results.csv", "max_rows_preview": 2, "describe": True}},
        ],
    },
    "b3_recovery": {
        "module": "B3",
        "operation": "execute_tool_calls",
        "tools_config": "../configs/tools.yaml",
        "toolset": "basic_tools",
        "enable_recovery": True,
        "enable_cache": True,
        "tool_calls": [
            {"id": "call_recover_001", "name": " calculator ", "args": "{\"expression\":\"23 * 17 + 9\"}"},
            {"id": "call_recover_002", "name": " table_analyzer ", "args": {"path": " tables/results.csv ", "max_rows_preview": "2", "describe": "true"}},
        ],
    },
    "b3_cache": {
        "module": "B3",
        "operation": "execute_tool_calls",
        "tools_config": "../configs/tools.yaml",
        "toolset": "basic_tools",
        "enable_recovery": True,
        "enable_cache": True,
        "tool_calls": [
            {"id": "call_cache_001", "name": "calculator", "args": {"expression": "23 * 17 + 9"}},
            {"id": "call_cache_002", "name": "calculator", "args": {"expression": "23 * 17 + 9"}},
            {"id": "call_cache_003", "name": "table_analyzer", "args": {"path": "tables/results.csv", "max_rows_preview": 2, "describe": True}},
            {"id": "call_cache_004", "name": "table_analyzer", "args": {"describe": True, "max_rows_preview": 2, "path": "tables/results.csv"}},
        ],
    },
    "b5_load": {
        "module": "B5",
        "operation": "load_memory",
        "config": "../configs/memory.yaml",
        "selected_memory_ids": ["mem_football_worldcup_goalkeeper"],
        "use_global_memory": True,
        "query": "世界杯中门将的职责是什么？",
    },
    "b5_keyword": {
        "module": "B5",
        "operation": "keyword_retrieval",
        "config": "../configs/memory.yaml",
        "query": "世界杯中门将的职责是什么？",
        "top_k": 2,
        "use_global_memory": False,
        "min_score": 10,
    },
    "b5_vector": {
        "module": "B5",
        "operation": "vector_retrieval",
        "config": "../configs/memory.yaml",
        "query": "足球比赛中守门员负责哪些任务，点球时如何做扑救判断？",
        "top_k": 2,
        "use_global_memory": True,
    },
    "b5_compress_llm": {
        "module": "B5",
        "operation": "save_memory",
        "config": "../configs/memory.yaml",
        "save_type": "conversation",
        "save_input_path": "../data/memory_inputs/memory_save_long_input.json",
        "model_config": "../configs/model_b5_local.yaml",
    },
    "b5_save": {
        "module": "B5",
        "operation": "save_memory",
        "config": "../configs/memory.yaml",
        "conversation_id": "worldcup_match_review_001",
        "save_type": "conversation",
        "messages_path": "../data/memory_inputs/sample_messages_worldcup.json",
        "trace_path": "../data/memory_inputs/sample_trace_worldcup.json",
        "answer_path": "../data/memory_inputs/sample_final_answer_worldcup.md",
    },
}

DEMO_BY_ID = {item["id"]: item for item in DEMO_META}


def _public_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix()
    except ValueError:
        return str(path)


def _resolve_code_path(value: str | None) -> Path | None:
    if value is None:
        return None
    path = Path(value)
    if not path.is_absolute():
        path = CODE_ROOT / path
    return path.resolve()


def _safe_run_dir(operation: str) -> Path:
    stamp = re.sub(r"[^0-9A-Za-z_.-]+", "-", now_iso()).strip("-")
    name = re.sub(r"[^0-9A-Za-z_.-]+", "_", operation)[:48] or "run"
    base = OUTPUT_DIR / f"{stamp}_{name}"
    path = base
    counter = 1
    while path.exists():
        counter += 1
        path = Path(f"{base}_{counter}")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _read_history(limit: int = 30) -> list[dict]:
    log_path = OUTPUT_DIR / "webui_run_log.jsonl"
    if not log_path.is_file():
        return []
    records = []
    with log_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                records.append(json.loads(stripped))
            except json.JSONDecodeError:
                continue
    return records[-limit:]


def _clear_history() -> dict:
    log_path = OUTPUT_DIR / "webui_run_log.jsonl"
    count = len(_read_history(limit=1_000_000))
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    log_path.write_text("", encoding="utf-8")
    return {"cleared_records": count, "records": [], "log_path": _public_path(log_path)}


def _artifact(path: Path, kind: str) -> dict:
    return {"kind": kind, "path": _public_path(path), "exists": path.exists()}


def _run_b3_export(payload: dict, run_dir: Path) -> dict:
    schema = get_tools_schema(
        str(_resolve_code_path(payload.get("tools_config") or "../configs/tools.yaml")),
        str(payload.get("toolset") or "basic_tools"),
        str(run_dir),
        str(payload.get("schema_source") or "config"),
    )
    report_path = run_dir / "tool_schema_report.json"
    report = read_json(report_path) if report_path.is_file() else {}
    return {
        "status": "success",
        "module": "B3",
        "operation": "export_schema",
        "summary": {
            "tool_count": len(schema),
            "toolset": payload.get("toolset") or "basic_tools",
            "schema_source": payload.get("schema_source") or "config",
            "audit_status": report.get("status"),
        },
        "result": schema,
        "report": report,
        "artifacts": [
            _artifact(run_dir / "tools_schema.json", "tools_schema"),
            _artifact(run_dir / "tool_schema_report.json", "schema_report"),
            _artifact(run_dir / "tool_schema_audit.json", "schema_audit"),
        ],
    }


def _run_b3_execute(payload: dict, run_dir: Path) -> dict:
    tool_calls = payload.get("tool_calls")
    if not isinstance(tool_calls, list):
        raise ValueError("tool_calls must be a list")
    messages = execute_tool_calls(
        tool_calls,
        str(_resolve_code_path(payload.get("tools_config") or "../configs/tools.yaml")),
        payload.get("toolset") or "basic_tools",
        str(run_dir),
        bool(payload.get("enable_recovery", True)),
        bool(payload.get("enable_cache", True)),
        str(_resolve_code_path(payload.get("cache_dir"))) if payload.get("cache_dir") else None,
    )
    log_records = []
    log_path = run_dir / "tool_call_log.jsonl"
    if log_path.is_file():
        for line in log_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                log_records.append(json.loads(line))
    success_count = sum(1 for item in messages if item.get("status") == "success")
    cache_hits = sum(1 for item in log_records if item.get("cache", {}).get("hit") is True)
    recovered = sum(1 for item in log_records if item.get("recovery", {}).get("recovered") is True)
    return {
        "status": "success" if success_count == len(messages) else "partial",
        "module": "B3",
        "operation": "execute_tool_calls",
        "summary": {
            "tool_message_count": len(messages),
            "success_count": success_count,
            "error_count": len(messages) - success_count,
            "cache_hits": cache_hits,
            "recovered_calls": recovered,
        },
        "result": messages,
        "log_records": log_records,
        "artifacts": [
            _artifact(run_dir / "tool_messages.json", "tool_messages"),
            _artifact(run_dir / "tool_call_log.jsonl", "tool_call_log"),
            _artifact(run_dir / "tool_cache", "tool_cache"),
        ],
    }


def _run_b5_load(payload: dict, run_dir: Path) -> dict:
    result = load_memory(
        str(_resolve_code_path(payload.get("config") or "../configs/memory_keyword_football.yaml")),
        payload.get("selected_memory_ids") or [],
        bool(payload.get("use_global_memory", False)),
        payload.get("query"),
        str(run_dir),
        None,
    )
    return {
        "status": result.get("status", "success"),
        "module": "B5",
        "operation": "load_memory",
        "summary": {
            "selected_docs": len(result.get("selected_memory_docs", [])),
            "total_chars": result.get("total_chars", 0),
            "truncated": result.get("truncated", False),
        },
        "result": result,
        "artifacts": [_artifact(run_dir / "selected_memory.json", "selected_memory"), _artifact(run_dir / "memory_log.jsonl", "memory_log")],
    }


def _run_b5_keyword(payload: dict, run_dir: Path) -> dict:
    config = str(_resolve_code_path(payload.get("config") or "../configs/memory_keyword_football.yaml"))
    retrieval = search_memory_topk(
        config,
        str(payload.get("query") or ""),
        int(payload.get("top_k") or 3),
        bool(payload.get("use_global_memory", True)),
        int(payload.get("min_score") or 1),
        payload.get("min_keyword_hits"),
    )
    retrieved_ids = [item["memory_id"] for item in retrieval.get("retrieval_results", [])]
    result = load_memory(config, retrieved_ids, False, payload.get("query"), str(run_dir), retrieval)
    return {
        "status": result.get("status", "success"),
        "module": "B5",
        "operation": "keyword_retrieval",
        "summary": {
            "keywords": retrieval.get("keywords", []),
            "retrieved": len(retrieval.get("retrieval_results", [])),
            "loaded_docs": len(result.get("selected_memory_docs", [])),
        },
        "result": result,
        "artifacts": [_artifact(run_dir / "selected_memory.json", "selected_memory"), _artifact(run_dir / "memory_log.jsonl", "memory_log")],
    }


def _run_b5_vector(payload: dict, run_dir: Path) -> dict:
    config = str(_resolve_code_path(payload.get("config") or "../configs/memory_keyword_football.yaml"))
    retrieval = search_memory_vector_topk(
        config,
        str(payload.get("query") or ""),
        int(payload.get("top_k") or 3),
        bool(payload.get("use_global_memory", True)),
    )
    retrieved_ids = [item["memory_id"] for item in retrieval.get("retrieval_results", [])]
    result = load_memory(config, retrieved_ids, False, payload.get("query"), str(run_dir), retrieval)
    return {
        "status": result.get("status", "success"),
        "module": "B5",
        "operation": "vector_retrieval",
        "summary": {"retrieved": len(retrieval.get("retrieval_results", [])), "loaded_docs": len(result.get("selected_memory_docs", []))},
        "result": result,
        "artifacts": [_artifact(run_dir / "selected_memory.json", "selected_memory"), _artifact(run_dir / "memory_log.jsonl", "memory_log")],
    }


def _run_b5_save(payload: dict, run_dir: Path) -> dict:
    config_path = str(_resolve_code_path(payload.get("config") or "../configs/memory_keyword_football.yaml"))
    model_config = str(_resolve_code_path(payload.get("model_config"))) if payload.get("model_config") else None
    save_type = str(payload.get("save_type") or "conversation")
    conversation_id = str(payload.get("conversation_id") or "webui_demo")
    messages_path = _resolve_code_path(payload.get("messages_path"))
    trace_path = _resolve_code_path(payload.get("trace_path"))
    answer_path = _resolve_code_path(payload.get("answer_path"))

    if payload.get("save_input_path"):
        input_path = _resolve_code_path(payload.get("save_input_path"))
        data = read_json(input_path)
        if not isinstance(data, dict):
            raise ValueError("save_input_path must contain a JSON object")
        save_type = str(data.get("save_type") or save_type)
        conversation_id = str(data.get("conversation_id") or conversation_id)
        base = input_path.parent
        messages_path = (base / data["messages_path"]).resolve()
        trace_path = (base / data["trace_path"]).resolve()
        answer_path = (base / data["answer_path"]).resolve()

    if not messages_path or not trace_path or not answer_path:
        raise ValueError("save_memory requires save_input_path or messages_path/trace_path/answer_path")

    result = save_memory(
        config_path,
        conversation_id,
        save_type,
        str(messages_path),
        str(trace_path),
        str(answer_path),
        str(run_dir),
        model_config,
    )
    return {
        "status": result.get("status", "success"),
        "module": "B5",
        "operation": "save_memory",
        "summary": {
            "memory_id": result.get("memory_id"),
            "memory_type": result.get("memory_type"),
            "compressed": result.get("compressed"),
            "path": result.get("path"),
        },
        "result": result,
        "artifacts": [
            _artifact(run_dir / "saved_memory.json", "saved_memory"),
            _artifact(run_dir / "memory_llm_summary.json", "memory_llm_summary"),
            _artifact(run_dir / "memory_log.jsonl", "memory_log"),
        ],
    }


def _dispatch(payload: dict) -> dict:
    operation = payload.get("operation")
    if not isinstance(operation, str):
        raise ValueError("operation must be a string")
    run_dir = _safe_run_dir(operation)
    if payload.get("module") == "B3" and operation == "export_schema":
        return _run_b3_export(payload, run_dir)
    if payload.get("module") == "B3" and operation == "execute_tool_calls":
        return _run_b3_execute(payload, run_dir)
    if payload.get("module") == "B5" and operation == "load_memory":
        return _run_b5_load(payload, run_dir)
    if payload.get("module") == "B5" and operation == "keyword_retrieval":
        return _run_b5_keyword(payload, run_dir)
    if payload.get("module") == "B5" and operation == "vector_retrieval":
        return _run_b5_vector(payload, run_dir)
    if payload.get("module") == "B5" and operation == "save_memory":
        return _run_b5_save(payload, run_dir)
    raise ValueError(f"unsupported module/operation: {payload.get('module')} / {operation}")


class B35WebUIHandler(BaseHTTPRequestHandler):
    server_version = "B35WebUI/1.0"

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    def _send_json(self, payload: dict | list, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status: HTTPStatus, message: str, error_type: str = "RequestError") -> None:
        self._send_json({"error": {"type": error_type, "message": message}}, status)

    def _read_request_json(self) -> dict:
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise ValueError("invalid Content-Length") from exc
        if length > MAX_BODY_BYTES:
            raise ValueError("request body is too large")
        body = self.rfile.read(length)
        payload = json.loads(body.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("request body must be a JSON object")
        return payload

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        try:
            if path == "/api/health":
                self._send_json({"status": "ok", "output_dir": _public_path(OUTPUT_DIR)})
            elif path == "/api/demos":
                self._send_json({"demos": DEMO_META, "counts": {"total": len(DEMO_META), "b3": sum(1 for item in DEMO_META if item["module"] == "B3"), "b5": sum(1 for item in DEMO_META if item["module"] == "B5")}})
            elif path == "/api/sample":
                demo_id = query.get("id", [""])[0]
                if demo_id not in SAMPLES:
                    raise ValueError(f"unknown demo id: {demo_id}")
                self._send_json({"id": demo_id, "input": SAMPLES[demo_id]})
            elif path == "/api/history":
                self._send_json({"records": _read_history()})
            elif path.startswith("/api/"):
                self._send_error_json(HTTPStatus.NOT_FOUND, f"unknown API path: {path}")
            else:
                self._serve_static(path)
        except FileNotFoundError as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, str(exc), type(exc).__name__)
        except Exception as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc), type(exc).__name__)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/clear_history":
            try:
                self._send_json(_clear_history())
            except Exception as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc), type(exc).__name__)
            return
        if parsed.path != "/api/run":
            self._send_error_json(HTTPStatus.NOT_FOUND, f"unknown API path: {parsed.path}")
            return
        try:
            request = self._read_request_json()
            payload = request.get("input") if isinstance(request.get("input"), dict) else request
            started = perf_counter()
            result = _dispatch(payload)
            latency_ms = round((perf_counter() - started) * 1000, 3)
            result["latency_ms"] = latency_ms
            result["output_dir"] = _public_path(OUTPUT_DIR)
            append_jsonl(
                {
                    "timestamp": now_iso(),
                    "module": result.get("module"),
                    "operation": result.get("operation"),
                    "status": result.get("status"),
                    "latency_ms": latency_ms,
                    "summary": result.get("summary"),
                    "artifacts": result.get("artifacts", []),
                },
                OUTPUT_DIR / "webui_run_log.jsonl",
            )
            result["history"] = _read_history()
            self._send_json(result)
        except Exception as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc), type(exc).__name__)

    def _serve_static(self, request_path: str) -> None:
        relative = unquote(request_path.lstrip("/")) or "index.html"
        target = (WEB_ROOT / relative).resolve()
        try:
            target.relative_to(WEB_ROOT.resolve())
        except ValueError:
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        body = target.read_bytes()
        content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.end_headers()
        self.wfile.write(body)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Serve the B3/B5 demo WebUI.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18089)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not (WEB_ROOT / "index.html").is_file():
        print(f"fatal: missing WebUI file: {WEB_ROOT / 'index.html'}", file=sys.stderr)
        return 1
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    ThreadingTCPServer.allow_reuse_address = True
    with ThreadingTCPServer((args.host, args.port), B35WebUIHandler) as httpd:
        print(f"B3/B5 WebUI: http://{args.host}:{args.port}/")
        print(f"Output directory: {OUTPUT_DIR}")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nB3/B5 WebUI stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
