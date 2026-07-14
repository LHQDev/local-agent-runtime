from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingTCPServer
from urllib.parse import parse_qs, unquote, urlparse


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CODE_ROOT = PROJECT_ROOT / "code"
DATA_ROOT = PROJECT_ROOT / "data"
CONFIG_ROOT = PROJECT_ROOT / "configs"
OUTPUT_ROOT = PROJECT_ROOT / "outputs" / "B1_webui"
WEB_ROOT = PROJECT_ROOT / "webui_b1"
WEB_DIST = WEB_ROOT / "dist"
MAX_BODY_BYTES = 2_000_000
DEFAULT_CORS_ORIGINS = {
    "http://127.0.0.1:5178",
    "http://localhost:5178",
    "http://127.0.0.1:4178",
    "http://localhost:4178",
}

PROCESS_LOCK = threading.Lock()
ACTIVE_PROCESSES: dict[str, subprocess.Popen] = {}


SCENARIOS = [
    {
        "id": "live_chat",
        "title": "实时对话",
        "short_description": "像聊天一样连续输入，右侧同步看历史和 trace。",
        "description": "用于演示 B1 的对话入口：每次发送都会带上当前会话历史运行 B1，并在右侧展示 messages、trace 和最终回答。",
        "kind": "chat",
        "input_path": DATA_ROOT / "runtime_input.json",
        "output_name": "B1_live_chat",
        "input_label": "chat session from data/runtime_input.json",
        "checks": [
            {"key": "trace", "label": "生成实时对话 trace.json"},
            {"key": "messages", "label": "messages 保留对话历史"},
            {"key": "final_answer", "label": "返回本轮 final_answer"},
        ],
    },
    {
        "id": "multi_turn",
        "title": "多轮对话",
        "short_description": "展示 turn_N 与完整历史消息。",
        "description": "运行多轮样例，验证 B1 不重建空 messages，而是在同一上下文中追加用户轮次。",
        "kind": "single",
        "input_path": DATA_ROOT / "b1_adv_multi_turn.json",
        "output_name": "B1_multi_turn",
        "input_label": "data/b1_adv_multi_turn.json",
        "checks": [
            {"key": "trace", "label": "根 trace 汇总多轮"},
            {"key": "turns", "label": "生成 turn_N 子目录"},
            {"key": "messages", "label": "根 messages 保留完整历史"},
        ],
    },
    {
        "id": "checkpoint_resume",
        "title": "断点续跑",
        "short_description": "停止进程，保留 checkpoint，再 resume。",
        "description": "后台运行 B1 后可停止进程，检查 checkpoint.json；resume 时后端注入 resume=true。",
        "kind": "single",
        "input_path": DATA_ROOT / "b1_adv_multi_turn.json",
        "output_name": "B1_checkpoint_resume",
        "input_label": "data/b1_adv_multi_turn.json",
        "checks": [
            {"key": "checkpoint", "label": "中断后可看到 checkpoint.json"},
            {"key": "trace", "label": "恢复后生成 trace.json"},
            {"key": "final_answer", "label": "恢复后生成 final_answer.md"},
        ],
    },
    {
        "id": "batch",
        "title": "批量任务",
        "short_description": "展示 batch_results 和独立 outdir。",
        "description": "运行 batch 输入数组，查看 total/success/error，以及每个 conversation_id 的独立输出目录。",
        "kind": "batch",
        "input_path": DATA_ROOT / "b1_adv_batch_input.json",
        "output_name": "B1_batch",
        "input_label": "data/b1_adv_batch_input.json",
        "checks": [
            {"key": "batch", "label": "生成 batch_results.json"},
            {"key": "final_answer", "label": "每个任务返回 final_answer"},
            {"key": "trace", "label": "子任务生成 trace.json"},
        ],
    },
    {
        "id": "history_compression",
        "title": "历史压缩",
        "short_description": "低上下文阈值触发 compress_events。",
        "description": "基于多轮样例追加更多轮次，并使用低 max_input_tokens 临时 model 配置触发 B1 的历史压缩逻辑。",
        "kind": "single",
        "input_path": DATA_ROOT / "b1_adv_multi_turn.json",
        "output_name": "B1_history_compression",
        "input_label": "generated from data/b1_adv_multi_turn.json",
        "checks": [
            {"key": "compression", "label": "trace 记录 compress_events"},
            {"key": "messages", "label": "SystemMessage 保留压缩摘要"},
            {"key": "trace", "label": "压缩后仍完成 trace.json"},
        ],
    },
    {
        "id": "prompt_switch",
        "title": "Prompt 切换",
        "short_description": "按轮次切换 system prompt。",
        "description": "基于多轮样例注入 prompt_switches，验证 B1 在指定用户轮次后切换 SystemMessage。",
        "kind": "single",
        "input_path": DATA_ROOT / "b1_adv_multi_turn.json",
        "output_name": "B1_prompt_switch",
        "input_label": "generated from data/b1_adv_multi_turn.json",
        "checks": [
            {"key": "prompt", "label": "trace 记录 prompt_switch_events"},
            {"key": "messages", "label": "SystemMessage 更新为新 prompt"},
            {"key": "trace", "label": "切换后仍完成 trace.json"},
        ],
    },
]

SCENARIO_BY_ID = {item["id"]: item for item in SCENARIOS}

COMPRESSION_EXTRA_TURNS = [
    {"user_input": "继续用一句话概括刚才的搜索结果和它对这次出游安排的帮助。"},
    {"user_input": "再说明这次出游中，哪些安排是必须提前准备的，哪些可以根据当天情况调整。"},
    {"user_input": "把前面的内容压缩成两条适合和家人讨论的出游建议。"},
    {"user_input": "最后说明如果预算不超过 300 元，应该优先控制哪些开销。"},
]

def with_compression_turns(turns: list[dict]) -> list[dict]:
    merged = list(turns)
    seen = {item.get("user_input") for item in merged if isinstance(item, dict)}
    for item in COMPRESSION_EXTRA_TURNS:
        if item["user_input"] not in seen:
            merged.append(dict(item))
    return merged


def read_json(path: Path):
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def write_json(value, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def read_text(path: Path) -> str:
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def public_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix()
    except ValueError:
        return str(path)


def scenario_outdir(scenario: dict) -> Path:
    return OUTPUT_ROOT / scenario["output_name"]


def resolve_from_file(value: str, source_file: Path) -> Path:
    path = Path(value)
    if path.is_absolute():
        return path
    return (source_file.parent / path).resolve()


def relpath_for_runtime(target: Path, runtime_dir: Path) -> str:
    return Path(os.path.relpath(target.resolve(), runtime_dir.resolve())).as_posix()


def normalize_runtime_payload(
    payload: dict,
    source_file: Path,
    scenario_id: str,
    *,
    runtime_dir: Path,
    resume: bool = False,
) -> dict:
    normalized = dict(payload)
    if "system_prompt_path" in normalized:
        normalized["system_prompt_path"] = relpath_for_runtime(
            resolve_from_file(normalized["system_prompt_path"], source_file),
            runtime_dir,
        )
    if scenario_id == "history_compression":
        normalized["conversation_id"] = "conv_history_compress_001"
        normalized["turns"] = with_compression_turns(list(normalized.get("turns", [])))
        normalized["prompt_switches"] = []
    elif scenario_id == "prompt_switch":
        normalized["conversation_id"] = "conv_prompt_switch_001"
        normalized["prompt_switches"] = [
            {
                "after_user_turn": 1,
                "prompt_path": relpath_for_runtime(PROJECT_ROOT / "prompts" / "brief_agent.txt", runtime_dir),
            }
        ]
    elif scenario_id == "live_chat":
        normalized["conversation_id"] = normalized.get("conversation_id") or "conv_live_chat_001"
        normalized["save_memory"] = "none"
        switches = []
        for switch in normalized.get("prompt_switches", []):
            item = dict(switch)
            if "prompt_path" in item:
                item["prompt_path"] = relpath_for_runtime(resolve_from_file(item["prompt_path"], source_file), runtime_dir)
            switches.append(item)
        normalized["prompt_switches"] = switches
    else:
        switches = []
        for switch in normalized.get("prompt_switches", []):
            item = dict(switch)
            if "prompt_path" in item:
                item["prompt_path"] = relpath_for_runtime(resolve_from_file(item["prompt_path"], source_file), runtime_dir)
            switches.append(item)
        normalized["prompt_switches"] = switches
    if resume:
        normalized["resume"] = True
    return normalized


def normalize_batch_payload(tasks: list, source_file: Path, *, runtime_dir: Path) -> list:
    normalized_tasks = []
    for task in tasks:
        item = dict(task)
        if "system_prompt_path" in item:
            item["system_prompt_path"] = relpath_for_runtime(resolve_from_file(item["system_prompt_path"], source_file), runtime_dir)
        normalized_tasks.append(item)
    return normalized_tasks


def scenario_sample(scenario: dict):
    payload = read_json(scenario["input_path"])
    if scenario["kind"] == "batch":
        return payload
    sample = dict(payload)
    if scenario["id"] == "live_chat":
        sample["conversation_id"] = "conv_live_chat_001"
        sample["user_input"] = "请用一句话介绍 B1 Agent Runtime。"
        sample["turns"] = []
        sample["save_memory"] = "none"
        sample["prompt_switches"] = []
    elif scenario["id"] == "history_compression":
        sample["conversation_id"] = "conv_history_compress_001"
        sample["turns"] = with_compression_turns(list(sample.get("turns", [])))
        sample["prompt_switches"] = []
    elif scenario["id"] == "prompt_switch":
        sample["conversation_id"] = "conv_prompt_switch_001"
        sample["prompt_switches"] = [{"after_user_turn": 1, "prompt_path": "../prompts/brief_agent.txt"}]
    return sample


def materialize_input(scenario: dict, payload, *, resume: bool = False) -> Path:
    runtime_dir = OUTPUT_ROOT / "_runtime_inputs"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    if scenario["kind"] == "batch":
        if not isinstance(payload, list):
            raise ValueError("batch scenario input must be a JSON array")
        normalized = normalize_batch_payload(payload, scenario["input_path"], runtime_dir=runtime_dir)
        target = runtime_dir / f"{scenario['id']}_batch_input.json"
    else:
        if not isinstance(payload, dict):
            raise ValueError("runtime input must be a JSON object")
        normalized = normalize_runtime_payload(
            payload,
            scenario["input_path"],
            scenario["id"],
            runtime_dir=runtime_dir,
            resume=resume,
        )
        target = runtime_dir / f"{scenario['id']}{'_resume' if resume else ''}_runtime_input.json"
    write_json(normalized, target)
    return target


def low_context_model_config() -> Path:
    target = OUTPUT_ROOT / "_configs" / "model_low_context.yaml"
    source = CONFIG_ROOT / "model.yaml"
    text = source.read_text(encoding="utf-8", errors="replace")
    if re.search(r"max_input_tokens:\s*\d+", text):
        text = re.sub(r"max_input_tokens:\s*\d+", "max_input_tokens: 80", text)
    else:
        text += "\ncontext:\n  max_input_tokens: 80\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")
    return target


def build_command(scenario: dict, input_path: Path, outdir: Path, llm_mode: str) -> list[str]:
    command = [sys.executable, "b1_agent_runtime.py"]
    input_payload = read_json(input_path) if input_path.is_file() else {}
    use_low_context = scenario["id"] == "history_compression" or (
        scenario["id"] == "live_chat" and bool(input_payload.get("_compress_demo"))
    )
    model_config = low_context_model_config() if use_low_context else CONFIG_ROOT / "model.yaml"
    if scenario["kind"] == "batch":
        command.extend(
            [
                "--batch",
                str(input_path),
                "--tools_config",
                str(CONFIG_ROOT / "tools.yaml"),
                "--memory_config",
                str(CONFIG_ROOT / "memory.yaml"),
                "--model_config",
                str(model_config),
                "--llm_mode",
                llm_mode,
                "--max_workers",
                "2",
                "--outdir",
                str(outdir),
            ]
        )
    else:
        command.extend(
            [
                "--input",
                str(input_path),
                "--tools_config",
                str(CONFIG_ROOT / "tools.yaml"),
                "--memory_config",
                str(CONFIG_ROOT / "memory.yaml"),
                "--model_config",
                str(model_config),
                "--llm_mode",
                llm_mode,
                "--outdir",
                str(outdir),
            ]
        )
    return command


def clear_output(outdir: Path) -> None:
    resolved = outdir.resolve()
    resolved.relative_to(OUTPUT_ROOT.resolve())
    if outdir.exists():
        shutil.rmtree(outdir)
    outdir.mkdir(parents=True, exist_ok=True)


def run_command_sync(scenario_id: str, command: list[str], outdir: Path) -> dict:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    completed = subprocess.run(
        command,
        cwd=str(CODE_ROOT),
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=600,
    )
    process = {
        "scenario": scenario_id,
        "command": command,
        "returncode": completed.returncode,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
    }
    write_json(process, outdir / "webui_process.json")
    return process


def run_command_async(scenario_id: str, command: list[str], outdir: Path) -> dict:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    stdout_path = outdir / "webui_stdout.log"
    stderr_path = outdir / "webui_stderr.log"
    stdout = stdout_path.open("w", encoding="utf-8", newline="\n")
    stderr = stderr_path.open("w", encoding="utf-8", newline="\n")
    process = subprocess.Popen(
        command,
        cwd=str(CODE_ROOT),
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=stdout,
        stderr=stderr,
    )
    with PROCESS_LOCK:
        ACTIVE_PROCESSES[scenario_id] = process
    meta = {
        "scenario": scenario_id,
        "command": command,
        "pid": process.pid,
        "stdout_path": public_path(stdout_path),
        "stderr_path": public_path(stderr_path),
    }
    write_json(meta, outdir / "webui_process.json")
    return meta


def active_process_info(scenario_id: str) -> dict | None:
    with PROCESS_LOCK:
        process = ACTIVE_PROCESSES.get(scenario_id)
        if not process:
            return None
        code = process.poll()
        if code is not None:
            ACTIVE_PROCESSES.pop(scenario_id, None)
            return {"active": False, "returncode": code}
        return {"active": True, "pid": process.pid}


def stop_process(scenario_id: str) -> dict:
    with PROCESS_LOCK:
        process = ACTIVE_PROCESSES.pop(scenario_id, None)
    if not process:
        return {"stopped": False, "message": "no active process"}
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)
    return {"stopped": True, "returncode": process.returncode}


def load_turn_outputs(outdir: Path) -> list[dict]:
    turns = []
    for turn_dir in sorted(outdir.glob("turn_*"), key=lambda path: path.name):
        if not turn_dir.is_dir():
            continue
        turns.append(
            {
                "name": turn_dir.name,
                "trace": read_json(turn_dir / "trace.json") if (turn_dir / "trace.json").is_file() else None,
                "final_answer": read_text(turn_dir / "final_answer.md"),
                "messages": read_json(turn_dir / "messages.json") if (turn_dir / "messages.json").is_file() else [],
            }
        )
    return turns


def load_result(scenario: dict) -> dict:
    outdir = scenario_outdir(scenario)
    trace_path = outdir / "trace.json"
    messages_path = outdir / "messages.json"
    batch_path = outdir / "batch_results.json"
    result = {
        "scenario": scenario["id"],
        "output_dir": public_path(outdir),
        "exists": outdir.exists(),
        "checkpoint_exists": (outdir / "checkpoint.json").is_file(),
        "process": read_json(outdir / "webui_process.json") if (outdir / "webui_process.json").is_file() else None,
        "active": False,
        "trace": read_json(trace_path) if trace_path.is_file() else None,
        "messages": read_json(messages_path) if messages_path.is_file() else [],
        "final_answer": read_text(outdir / "final_answer.md"),
        "tool_messages": read_json(outdir / "tool_messages.json") if (outdir / "tool_messages.json").is_file() else [],
        "turn_outputs": load_turn_outputs(outdir),
        "batch_results": read_json(batch_path) if batch_path.is_file() else None,
    }
    process_info = active_process_info(scenario["id"])
    if process_info:
        result["active"] = process_info.get("active", False)
        result["process_state"] = process_info
    if scenario["kind"] == "batch" and result["batch_results"]:
        first_trace = None
        for item in result["batch_results"].get("results", []):
            trace_file = Path(item.get("outdir", "")) / "trace.json"
            if trace_file.is_file():
                first_trace = read_json(trace_file)
                break
        result["trace"] = result["trace"] or first_trace
        if not result["final_answer"]:
            answers = [item.get("final_answer", "") for item in result["batch_results"].get("results", []) if item.get("final_answer")]
            result["final_answer"] = "\n\n".join(answers[:3])
    return result


def allowed_cors_origins() -> set[str]:
    raw = os.environ.get("B1_WEBUI_CORS_ORIGINS", "")
    configured = {item.strip().rstrip("/") for item in raw.split(",") if item.strip()}
    return configured or DEFAULT_CORS_ORIGINS


class B1WebUIHandler(BaseHTTPRequestHandler):
    server_version = "B1WebUI/1.0"

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    def send_cors_headers(self) -> None:
        origin = (self.headers.get("Origin") or "").rstrip("/")
        allowed = allowed_cors_origins()
        if origin and ("*" in allowed or origin in allowed):
            self.send_header("Access-Control-Allow-Origin", origin if "*" not in allowed else "*")
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "86400")

    def send_json(self, payload, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, status: HTTPStatus, message: str, error_type: str = "RequestError") -> None:
        self.send_json({"error": {"type": error_type, "message": message}}, status)

    def read_request_json(self) -> dict:
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise ValueError("invalid Content-Length") from exc
        if length > MAX_BODY_BYTES:
            raise ValueError("request body is too large")
        body = self.rfile.read(length)
        payload = json.loads(body.decode("utf-8") or "{}")
        if not isinstance(payload, dict):
            raise ValueError("request body must be a JSON object")
        return payload

    def do_OPTIONS(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/"):
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Content-Length", "0")
            self.send_cors_headers()
            self.end_headers()
        else:
            self.send_error(HTTPStatus.NOT_FOUND, f"unknown path: {parsed.path}")

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/api/scenarios":
                self.send_json(
                    {
                        "scenarios": [
                            {
                                **scenario,
                                "input_path": public_path(scenario["input_path"]),
                                "output_dir": public_path(scenario_outdir(scenario)),
                                "sample_input": scenario_sample(scenario),
                            }
                            for scenario in SCENARIOS
                        ]
                    }
                )
            elif parsed.path == "/api/result":
                query = parse_qs(parsed.query)
                scenario = self.resolve_scenario(query.get("scenario", [""])[0])
                self.send_json(load_result(scenario))
            elif parsed.path == "/api/health":
                self.send_json({"status": "ok", "project_root": str(PROJECT_ROOT), "web_dist": WEB_DIST.is_dir()})
            elif parsed.path.startswith("/api/"):
                self.send_error_json(HTTPStatus.NOT_FOUND, f"unknown API path: {parsed.path}")
            else:
                self.serve_static(parsed.path)
        except Exception as exc:
            self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc), type(exc).__name__)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/api/run":
                payload = self.read_request_json()
                scenario = self.resolve_scenario(payload.get("scenario"))
                llm_mode = payload.get("llm_mode") or "mock"
                if llm_mode not in {"mock", "prompt_json"}:
                    raise ValueError("llm_mode must be mock or prompt_json")
                async_run = bool(payload.get("async"))
                runtime_input = payload.get("input", scenario_sample(scenario))
                outdir = scenario_outdir(scenario)
                clear_output(outdir)
                input_path = materialize_input(scenario, runtime_input)
                command = build_command(scenario, input_path, outdir, llm_mode)
                process = run_command_async(scenario["id"], command, outdir) if async_run else run_command_sync(scenario["id"], command, outdir)
                result = load_result(scenario)
                result["process"] = process
                self.send_json({"process": process, "result": result})
            elif parsed.path == "/api/stop":
                payload = self.read_request_json()
                scenario = self.resolve_scenario(payload.get("scenario"))
                process = stop_process(scenario["id"])
                self.send_json({"process": process, "result": load_result(scenario)})
            elif parsed.path == "/api/resume":
                payload = self.read_request_json()
                scenario = self.resolve_scenario(payload.get("scenario"))
                llm_mode = payload.get("llm_mode") or "mock"
                runtime_input = payload.get("input", scenario_sample(scenario))
                outdir = scenario_outdir(scenario)
                outdir.mkdir(parents=True, exist_ok=True)
                input_path = materialize_input(scenario, runtime_input, resume=True)
                command = build_command(scenario, input_path, outdir, llm_mode)
                process = run_command_sync(scenario["id"], command, outdir)
                result = load_result(scenario)
                result["process"] = process
                self.send_json({"process": process, "result": result})
            else:
                self.send_error_json(HTTPStatus.NOT_FOUND, f"unknown API path: {parsed.path}")
        except Exception as exc:
            self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc), type(exc).__name__)

    def resolve_scenario(self, scenario_id: str | None) -> dict:
        scenario = SCENARIO_BY_ID.get(str(scenario_id or ""))
        if not scenario:
            raise ValueError(f"unknown scenario: {scenario_id}")
        return scenario

    def serve_static(self, request_path: str) -> None:
        root = WEB_DIST if (WEB_DIST / "index.html").is_file() else WEB_ROOT
        relative = unquote(request_path.lstrip("/")) or "index.html"
        target = (root / relative).resolve()
        try:
            target.relative_to(root.resolve())
        except ValueError:
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            target = root / "index.html"
        if not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "build webui_b1 first with npm run build")
            return
        content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        body = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Serve the B1 Agent Runtime WebUI.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18088)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    ThreadingTCPServer.allow_reuse_address = True
    with ThreadingTCPServer((args.host, args.port), B1WebUIHandler) as httpd:
        print(f"B1 WebUI: http://{args.host}:{args.port}/")
        print(f"Project root: {PROJECT_ROOT}")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nB1 WebUI stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
