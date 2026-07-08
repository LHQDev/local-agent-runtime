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
from urllib.parse import unquote, urlparse

try:
    import jieba as _jieba  # noqa: F401
except ImportError:
    import types

    def _fallback_lcut(text: str) -> list[str]:
        return re.findall(r"[A-Za-z0-9_.-]+|[\u4e00-\u9fff]{1,4}", text or "")

    sys.modules["jieba"] = types.SimpleNamespace(lcut=_fallback_lcut)

from b1_agent_runtime import run_agent
from common.io_utils import append_jsonl, read_json, read_yaml, write_json, write_text
from common.logging_utils import now_iso
from run_full_demo import _build_report


PROJECT_ROOT = Path(__file__).resolve().parents[1]
WEB_ROOT = PROJECT_ROOT / "webui_full_demo"
OUTPUT_ROOT = PROJECT_ROOT / "outputs" / "full_demo_webui"
RUNTIME_INPUT_ROOT = OUTPUT_ROOT / "_runtime_inputs"
MAX_BODY_BYTES = 3_000_000


class ReusableThreadingTCPServer(ThreadingTCPServer):
    allow_reuse_address = True


def _public_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix()
    except ValueError:
        return str(path)


def _read_text(path: Path) -> str:
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def _safe_id(value: str) -> str:
    safe = re.sub(r"[^0-9A-Za-z_.-]+", "_", value.strip())
    return safe.strip("._") or "conversation"


def _safe_run_dir(conversation_id: str) -> Path:
    stamp = re.sub(r"[^0-9A-Za-z_.-]+", "-", now_iso()).strip("-")
    base = OUTPUT_ROOT / f"{stamp}_{_safe_id(conversation_id)[:48]}"
    path = base
    counter = 1
    while path.exists():
        counter += 1
        path = Path(f"{base}_{counter}")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _history_path() -> Path:
    return OUTPUT_ROOT / "webui_run_log.jsonl"


def _read_history(limit: int = 50) -> list[dict]:
    path = _history_path()
    if not path.is_file():
        return []
    records = []
    with path.open("r", encoding="utf-8") as handle:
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
    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    count = len(_read_history(limit=1_000_000))
    _history_path().write_text("", encoding="utf-8")
    return {"cleared_records": count, "records": [], "log_path": _public_path(_history_path())}


def _artifact(path: Path, kind: str) -> dict:
    return {"kind": kind, "path": _public_path(path), "exists": path.exists()}


def _list_plan_artifacts(outdir: Path) -> list[dict]:
    artifacts = []
    for path in sorted(outdir.rglob("*plan*.json")):
        if path.is_file():
            artifacts.append(_artifact(path, "b4_plan"))
    return artifacts


def _memory_root_options() -> list[dict]:
    options = []
    for path in sorted(PROJECT_ROOT.iterdir(), key=lambda item: item.name):
        if not path.is_dir():
            continue
        if not (path.name == "memory" or path.name.startswith("memory_")):
            continue
        index_path = path / "memory_index.json"
        has_layout = index_path.is_file() or (path / "global").is_dir() or (path / "conversations").is_dir()
        if has_layout:
            options.append(
                {
                    "name": path.name,
                    "path": _public_path(path),
                    "index_exists": index_path.is_file(),
                }
            )
    return options


def _default_memory_root_name() -> str:
    try:
        config = read_yaml(PROJECT_ROOT / "configs" / "memory.yaml")
        root = config.get("memory", {}).get("root_dir")
        if isinstance(root, str) and root.strip():
            path = Path(root)
            if not path.is_absolute():
                path = (PROJECT_ROOT / "configs" / path).resolve()
            return path.name
    except Exception:
        pass
    return "memory"


def _resolve_memory_root(options: dict) -> Path:
    mode = str(options.get("memory_root_mode") or "existing")
    raw_name = str(options.get("new_memory_root") if mode == "new" else options.get("memory_root") or "").strip()
    if not raw_name:
        raw_name = _default_memory_root_name()
    name = _safe_id(raw_name)
    if not name.startswith("memory"):
        name = f"memory_{name}"
    root = (PROJECT_ROOT / name).resolve()
    root.relative_to(PROJECT_ROOT.resolve())
    return root


def _ensure_memory_root(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "global").mkdir(exist_ok=True)
    (root / "conversations").mkdir(exist_ok=True)
    index_path = root / "memory_index.json"
    if not index_path.exists():
        write_json({}, index_path)


def _normalize_memory_ids(memory_ids: list[str], memory_root: Path) -> list[str]:
    index_path = memory_root / "memory_index.json"
    try:
        index = read_json(index_path)
    except Exception:
        index = {}
    if not isinstance(index, dict):
        index = {}
    normalized = []
    for raw_id in memory_ids:
        memory_id = str(raw_id).strip()
        if not memory_id:
            continue
        candidates = [
            memory_id,
            f"mem_conversation_{memory_id}",
            f"mem_global_{memory_id}",
        ]
        resolved = next((item for item in candidates if item in index), memory_id)
        normalized.append(resolved)
    return list(dict.fromkeys(normalized))


def _materialize_memory_config(options: dict, outdir: Path) -> tuple[Path, Path]:
    memory_root = _resolve_memory_root(options)
    _ensure_memory_root(memory_root)
    base_config_path = PROJECT_ROOT / "configs" / "memory.yaml"
    base = read_yaml(base_config_path)
    memory_config = dict(base.get("memory", {}) if isinstance(base, dict) else {})
    memory_config.update(
        {
            "root_dir": str(memory_root),
            "global_memory_dir": "global",
            "conversation_memory_dir": "conversations",
            "index_path": "memory_index.json",
        }
    )
    vector_config = dict(memory_config.get("vector_retrieval", {}) if isinstance(memory_config.get("vector_retrieval"), dict) else {})
    cache_dir = vector_config.get("cache_dir")
    if isinstance(cache_dir, str) and cache_dir.strip():
        cache_path = Path(cache_dir)
        if not cache_path.is_absolute():
            cache_path = (base_config_path.parent / cache_path).resolve()
        vector_config["cache_dir"] = str(cache_path)
    if vector_config:
        memory_config["vector_retrieval"] = vector_config
    compression = dict(memory_config.get("compression", {}) if isinstance(memory_config.get("compression"), dict) else {})
    compression["enabled"] = False
    compression["method"] = "none"
    memory_config["compression"] = compression
    config_path = outdir / "webui_memory_config.yaml"
    write_json({"memory": memory_config}, config_path)
    return config_path, memory_root


def _extract_user_inputs(messages: list[dict], fallback: str) -> list[str]:
    inputs = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("role") != "user":
            continue
        content = str(message.get("content", "")).strip()
        if content:
            inputs.append(content)
    if not inputs and fallback.strip():
        inputs.append(fallback.strip())
    if not inputs:
        raise ValueError("至少需要一条用户消息")
    return inputs


def _build_runtime_payload(payload: dict, outdir: Path) -> dict:
    options = payload.get("options") if isinstance(payload.get("options"), dict) else {}
    user_inputs = _extract_user_inputs(payload.get("messages") or [], str(payload.get("user_input", "")))
    conversation_id = _safe_id(str(payload.get("conversation_id") or f"webui_{now_iso()}"))
    memory_mode = str(options.get("memory_mode") or "off")
    if memory_mode not in {"off", "manual", "keyword", "vector"}:
        raise ValueError("memory_mode must be off, manual, keyword, or vector")
    selected_memory_ids = options.get("selected_memory_ids") or []
    if isinstance(selected_memory_ids, str):
        selected_memory_ids = [item.strip() for item in re.split(r"[,，\s]+", selected_memory_ids) if item.strip()]
    if not isinstance(selected_memory_ids, list) or not all(isinstance(item, str) for item in selected_memory_ids):
        raise ValueError("selected_memory_ids must be a string array")

    use_global_memory = bool(options.get("use_global_memory"))
    memory_retrieval_mode = "manual" if memory_mode in {"off", "manual"} else memory_mode
    if memory_mode == "off":
        selected_memory_ids = []
        use_global_memory = False

    save_memory = str(options.get("save_memory") or "none")
    if save_memory not in {"none", "conversation", "global"}:
        raise ValueError("save_memory must be none, conversation, or global")

    runtime = {
        "conversation_id": conversation_id,
        "user_input": user_inputs[0],
        "turns": [{"user_input": item} for item in user_inputs[1:]],
        "system_prompt_path": str(PROJECT_ROOT / "prompts" / "local_tool_agent.txt"),
        "selected_memory_ids": selected_memory_ids,
        "use_global_memory": use_global_memory,
        "memory_retrieval_mode": memory_retrieval_mode,
        "memory_top_k": int(options.get("memory_top_k") or 3),
        "toolset": str(options.get("toolset") or "basic_tools"),
        "max_turns": int(options.get("max_turns") or 3),
        "save_memory": save_memory,
        "enable_plan": bool(options.get("enable_plan")),
        "_webui_memory_mode": memory_mode,
    }

    prompt_text = str(options.get("system_prompt_text") or "").strip()
    if prompt_text:
        prompt_path = outdir / "webui_system_prompt.txt"
        write_text(prompt_text, prompt_path)
        runtime["system_prompt_path"] = str(prompt_path)
    return runtime


def _load_run_payload(outdir: Path, result: dict, runtime: dict, elapsed_ms: float) -> dict:
    trace_path = outdir / "trace.json"
    messages_path = outdir / "messages.json"
    selected_memory_path = outdir / "selected_memory.json"
    tools_schema_path = outdir / "tools_schema.json"
    tool_messages_path = outdir / "tool_messages.json"
    final_answer_path = outdir / "final_answer.md"
    report_path = outdir / "demo_report.md"
    try:
        write_text(_build_report(result, outdir), report_path)
    except Exception as exc:
        write_text(f"# Full Agent Demo Report\n\nreport build failed: {type(exc).__name__}: {exc}\n", report_path)

    trace = read_json(trace_path) if trace_path.is_file() else {}
    messages = read_json(messages_path) if messages_path.is_file() else []
    selected_memory = read_json(selected_memory_path) if selected_memory_path.is_file() else result.get("selected_memory", {})
    tools_schema = read_json(tools_schema_path) if tools_schema_path.is_file() else []
    tool_messages = read_json(tool_messages_path) if tool_messages_path.is_file() else []
    artifacts = [
        _artifact(outdir / "runtime_input.json", "runtime_input"),
        _artifact(outdir / "webui_memory_config.yaml", "memory_config"),
        _artifact(messages_path, "messages"),
        _artifact(trace_path, "trace"),
        _artifact(final_answer_path, "final_answer"),
        _artifact(selected_memory_path, "selected_memory"),
        _artifact(tools_schema_path, "tools_schema"),
        _artifact(tool_messages_path, "tool_messages"),
        _artifact(report_path, "demo_report"),
    ] + _list_plan_artifacts(outdir)
    summary = {
        "conversation_id": result.get("conversation_id"),
        "status": result.get("status"),
        "llm_mode": runtime.get("_webui_llm_mode"),
        "plan": "plan_and_execute" if runtime.get("enable_plan") else "none",
        "memory_mode": runtime.get("_webui_memory_mode", runtime.get("memory_retrieval_mode")),
        "memory_folder": runtime.get("_webui_memory_folder"),
        "tool_rounds_used": trace.get("tool_rounds_used"),
        "llm_call_count": trace.get("llm_call_count"),
        "total_turns": trace.get("total_turns", len([m for m in messages if m.get("role") == "user"])),
        "elapsed_ms": elapsed_ms,
        "output_dir": _public_path(outdir),
    }
    return {
        "summary": summary,
        "assistant_message": result.get("final_answer", _read_text(final_answer_path)),
        "trace": trace,
        "messages": messages,
        "selected_memory": selected_memory,
        "tools_schema_count": len(tools_schema) if isinstance(tools_schema, list) else None,
        "tool_messages": tool_messages,
        "artifacts": artifacts,
        "output_dir": _public_path(outdir),
        "report": _read_text(report_path),
        "history": _read_history(),
    }


def _run_chat(payload: dict) -> dict:
    started = perf_counter()
    provisional_id = str(payload.get("conversation_id") or "webui_conversation")
    outdir = _safe_run_dir(provisional_id)
    runtime = _build_runtime_payload(payload, outdir)
    runtime["_webui_llm_mode"] = str((payload.get("options") or {}).get("llm_mode") or "mock")
    memory_config_path, memory_root = _materialize_memory_config(payload.get("options") or {}, outdir)
    runtime["selected_memory_ids"] = _normalize_memory_ids(runtime.get("selected_memory_ids", []), memory_root)
    runtime["_webui_memory_folder"] = memory_root.name
    write_json({key: value for key, value in runtime.items() if not key.startswith("_")}, outdir / "runtime_input.json")
    result = run_agent(
        str(outdir / "runtime_input.json"),
        str(PROJECT_ROOT / "configs" / "tools.yaml"),
        str(memory_config_path),
        str(PROJECT_ROOT / "configs" / "model.yaml"),
        str(outdir),
        runtime["_webui_llm_mode"],
        raise_on_error=False,
    )
    elapsed_ms = round((perf_counter() - started) * 1000, 3)
    response = _load_run_payload(outdir, result, runtime, elapsed_ms)
    append_jsonl(
        {
            "timestamp": now_iso(),
            "conversation_id": result.get("conversation_id"),
            "status": result.get("status"),
            "llm_mode": runtime["_webui_llm_mode"],
            "plan": response["summary"]["plan"],
            "memory_mode": response["summary"]["memory_mode"],
            "memory_folder": response["summary"]["memory_folder"],
            "turns": response["summary"]["total_turns"],
            "elapsed_ms": elapsed_ms,
            "output_dir": response["output_dir"],
        },
        _history_path(),
    )
    response["history"] = _read_history()
    return response


class FullDemoWebUIHandler(BaseHTTPRequestHandler):
    server_version = "FullDemoWebUI/1.0"

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    def send_json(self, payload, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, status: HTTPStatus, message: str, error_type: str = "Error") -> None:
        self.send_json({"error": {"type": error_type, "message": message}}, status)

    def read_body_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY_BYTES:
            raise ValueError("request body too large")
        raw = self.rfile.read(length)
        if not raw:
            return {}
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("request body must be a JSON object")
        return payload

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/config":
            self.send_json(
                {
                    "defaults": {
                        "conversation_id": "webui_full_demo",
                        "llm_mode": "mock",
                        "toolset": "basic_tools",
                        "max_turns": 3,
                        "memory_mode": "off",
                        "memory_top_k": 3,
                        "memory_root": _default_memory_root_name(),
                        "enable_plan": False,
                        "save_memory": "none",
                    },
                    "memory_roots": _memory_root_options(),
                    "history": _read_history(),
                }
            )
            return
        if parsed.path == "/api/history":
            self.send_json({"records": _read_history()})
            return
        self.serve_static(parsed.path)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/api/chat":
                self.send_json(_run_chat(self.read_body_json()))
                return
            if parsed.path == "/api/clear_history":
                self.send_json(_clear_history())
                return
            self.send_error_json(HTTPStatus.NOT_FOUND, "unknown endpoint", "NotFound")
        except Exception as exc:
            self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc), type(exc).__name__)

    def serve_static(self, request_path: str) -> None:
        relative = unquote(request_path.lstrip("/")) or "index.html"
        target = (WEB_ROOT / relative).resolve()
        try:
            target.relative_to(WEB_ROOT.resolve())
        except ValueError:
            self.send_error_json(HTTPStatus.FORBIDDEN, "path escape is not allowed", "Forbidden")
            return
        if not target.is_file():
            self.send_error_json(HTTPStatus.NOT_FOUND, "file not found", "NotFound")
            return
        content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        body = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.end_headers()
        self.wfile.write(body)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Serve the full Agent demo WebUI.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18087)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    RUNTIME_INPUT_ROOT.mkdir(parents=True, exist_ok=True)
    with ReusableThreadingTCPServer((args.host, args.port), FullDemoWebUIHandler) as httpd:
        httpd.daemon_threads = True
        print(f"Full demo WebUI: http://{args.host}:{args.port}/")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nserver stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
