from __future__ import annotations

import argparse
import json
import mimetypes
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingTCPServer
from urllib.parse import parse_qs, unquote, urlparse

from b2_run_skill import SKILL_MODULES, run_skill
from common.io_utils import append_jsonl, read_json, write_json
from common.logging_utils import now_iso


PROJECT_ROOT = Path(__file__).resolve().parents[1]
WEB_ROOT = PROJECT_ROOT / "webui"
DATA_ROOT = PROJECT_ROOT / "data"
TOOL_INPUT_ROOT = DATA_ROOT / "tool_inputs"
OUTPUT_DIR = PROJECT_ROOT / "outputs" / "B2_webui"
MAX_BODY_BYTES = 1_000_000


SKILL_META = [
    {
        "name": "calculator",
        "label": "Calculator",
        "category": "基础",
        "description": "安全计算数学表达式。",
        "normal": "tool_input_calculator.json",
        "error": "tool_input_calculator_error.json",
    },
    {
        "name": "file_reader",
        "label": "File Reader",
        "category": "基础",
        "description": "读取 data 目录下的 txt/md 文件。",
        "normal": "tool_input_file_reader.json",
        "error": "tool_input_file_reader_error.json",
    },
    {
        "name": "local_file_search",
        "label": "Local Search",
        "category": "基础",
        "description": "搜索本地文档并返回片段、行号和分数。",
        "normal": "tool_input_file_search.json",
        "error": "tool_input_file_search_error.json",
    },
    {
        "name": "table_analyzer",
        "label": "Table Analyzer",
        "category": "基础",
        "description": "分析 CSV/TSV 表格结构和统计摘要。",
        "normal": "tool_input_table_analyzer.json",
        "error": "tool_input_table_analyzer_error.json",
    },
    {
        "name": "format_converter",
        "label": "Format Converter",
        "category": "基础",
        "description": "转换文本为 Markdown 或 JSON 并生成文件。",
        "normal": "tool_input_format_converter.json",
        "error": "tool_input_format_converter_error.json",
    },
    {
        "name": "document_reader",
        "label": "Document Reader",
        "category": "扩展",
        "description": "读取 data 目录下的 PDF/DOCX/PPTX 文档文本。",
        "normal": "tool_input_document_reader.json",
        "error": "tool_input_document_reader_error.json",
    },
    {
        "name": "read_then_convert",
        "label": "Read + Convert",
        "category": "扩展",
        "description": "读取文件后复用格式转换工具生成新文件。",
        "normal": "tool_input_read_then_convert.json",
        "error": "tool_input_read_then_convert_error.json",
    },
    {
        "name": "python_sandbox",
        "label": "Python Sandbox",
        "category": "扩展",
        "description": "在受限环境中运行短 Python 片段。",
        "normal": "tool_input_python_sandbox.json",
        "error": "tool_input_python_sandbox_error.json",
    },
    {
        "name": "python_unit_test_sandbox",
        "label": "Unit Test Sandbox",
        "category": "扩展",
        "description": "运行受限 Python 代码并验证表达式测试用例。",
        "normal": "tool_input_python_unit_test_sandbox.json",
        "error": "tool_input_python_unit_test_sandbox_error.json",
    },
    {
        "name": "web_search",
        "label": "Web Search",
        "category": "扩展",
        "description": "返回 mock 或真实搜索结果标题、链接和摘要。",
        "normal": "tool_input_web_search.json",
        "error": "tool_input_web_search_error.json",
        "live": "tool_input_web_search_live.json",
    },
]


META_BY_NAME = {item["name"]: item for item in SKILL_META}


def _sample_path(skill: str, kind: str) -> Path:
    meta = META_BY_NAME.get(skill)
    if not meta or skill not in SKILL_MODULES:
        raise ValueError(f"unknown skill: {skill}")
    if kind not in {"normal", "error", "live"}:
        raise ValueError(f"unknown sample kind: {kind}")
    filename = meta.get(kind)
    if not filename:
        raise FileNotFoundError(f"{kind} sample is not available for {skill}")
    path = (TOOL_INPUT_ROOT / filename).resolve()
    try:
        path.relative_to(TOOL_INPUT_ROOT.resolve())
    except ValueError as exc:
        raise ValueError("sample path escapes tool input root") from exc
    return path


def _read_history(limit: int = 20) -> list[dict]:
    log_path = OUTPUT_DIR / "skill_run_log.jsonl"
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
    log_path = OUTPUT_DIR / "skill_run_log.jsonl"
    cleared_records = len(_read_history(limit=1_000_000))
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    log_path.write_text("", encoding="utf-8")
    return {
        "cleared_records": cleared_records,
        "log_path": _public_path(log_path),
        "records": [],
    }


def _public_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix()
    except ValueError:
        return str(path)


class B2WebUIHandler(BaseHTTPRequestHandler):
    server_version = "B2WebUI/1.0"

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
        try:
            payload = json.loads(body.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON body: {exc}") from exc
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
            elif path == "/api/skills":
                self._send_json(
                    {
                        "skills": SKILL_META,
                        "counts": {
                            "total": len(SKILL_META),
                            "basic": sum(1 for item in SKILL_META if item["category"] == "基础"),
                            "extended": sum(1 for item in SKILL_META if item["category"] == "扩展"),
                        },
                    }
                )
            elif path == "/api/sample":
                skill = query.get("skill", [""])[0]
                kind = query.get("kind", ["normal"])[0]
                sample = read_json(_sample_path(skill, kind))
                self._send_json({"skill": skill, "kind": kind, "input": sample})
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
            payload = self._read_request_json()
            skill = payload.get("skill")
            input_data = payload.get("input")
            if not isinstance(skill, str) or skill not in SKILL_MODULES:
                raise ValueError("skill must be a registered B2 skill name")
            if not isinstance(input_data, dict):
                raise ValueError("input must be a JSON object")
            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
            result = run_skill(skill, input_data, str(DATA_ROOT), str(OUTPUT_DIR))
            result_path = OUTPUT_DIR / f"{skill}_result.json"
            write_json(result, result_path)
            append_jsonl(
                {
                    "timestamp": now_iso(),
                    "skill_name": skill,
                    "status": result["status"],
                    "result_path": str(result_path),
                    "latency_ms": result["latency_ms"],
                    "source": "webui",
                },
                OUTPUT_DIR / "skill_run_log.jsonl",
            )
            self._send_json(
                {
                    "result": result,
                    "result_path": _public_path(result_path),
                    "output_dir": _public_path(OUTPUT_DIR),
                    "history": _read_history(),
                }
            )
        except Exception as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc), type(exc).__name__)

    def _serve_static(self, request_path: str) -> None:
        relative = unquote(request_path.lstrip("/"))
        if not relative:
            relative = "index.html"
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
        content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        body = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Serve the B2 Skill WebUI.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18087)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not (WEB_ROOT / "index.html").is_file():
        print(f"fatal: missing WebUI file: {WEB_ROOT / 'index.html'}", file=sys.stderr)
        return 1
    ThreadingTCPServer.allow_reuse_address = True
    with ThreadingTCPServer((args.host, args.port), B2WebUIHandler) as httpd:
        print(f"B2 WebUI: http://{args.host}:{args.port}/")
        print(f"Output directory: {OUTPUT_DIR}")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nB2 WebUI stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
