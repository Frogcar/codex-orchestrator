#!/usr/bin/env python3
"""Zero-dependency MCP App server for Codex Orchestrator `workers` dashboard."""

from __future__ import annotations

import argparse
import ctypes
import datetime
import json
import os
import re
import subprocess
import sys
import traceback
from pathlib import Path
from typing import Any

APP_URI = "ui://codex-orchestrator/workers.html"
APP_MIME = "text/html;profile=mcp-app"
SERVER_INFO = {"name": "codex-orchestrator-workers", "version": "0.1.0"}
SUPPORTED_PROTOCOL_VERSIONS = {"2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"}

BASE_DIR = Path(__file__).resolve().parent
HTML_TEMPLATE_PATH = BASE_DIR / "workers_app.html"
SDK_PATH = BASE_DIR / "vendor" / "ext-apps-sdk.js"
COMPLETED_RETENTION_DAYS = 10
WORKER_SCOPE = (
    "active, failed, and interrupted Codex CLI tasks, "
    f"plus tasks completed in the last {COMPLETED_RETENTION_DAYS} days"
)

# Windows kernel32 constants for instantaneous PID liveness checks
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259


def now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def is_pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                if not ok:
                    return False
                return exit_code.value == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    else:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False


def safe_task_path(state_dir: Path, task_id: str) -> Path | None:
    if not task_id or "/" in task_id or "\\" in task_id or ".." in task_id:
        return None
    candidate = (state_dir / f"{task_id}.json").resolve()
    try:
        candidate.relative_to(state_dir.resolve())
    except ValueError:
        return None
    return candidate


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def derive_project_info(work_dir: str) -> tuple[str, str]:
    path = work_dir.strip() if isinstance(work_dir, str) else ""
    if not path:
        return "__unknown__", "未指定项目"

    normalized = path.replace("\\", "/")
    key = normalized.rstrip("/")
    if not key:
        return "/", path[0]
    if re.fullmatch(r"[A-Za-z]:/+", normalized):
        return normalized[:3].lower(), path[:3]

    name = key.rsplit("/", 1)[-1]
    if os.name == "nt" or re.match(r"^[A-Za-z]:", key):
        key = key.lower()
    return key, name


def parse_timestamp(value: Any) -> datetime.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        # Python 3.9/3.10 require a numeric UTC offset. Naive times are local.
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        return datetime.datetime.fromisoformat(value).astimezone()
    except (ValueError, OverflowError, OSError):
        return None


def completion_time(item: dict[str, Any], fp: Path) -> datetime.datetime | None:
    for field in ("endedAt", "updatedAt", "startedAt"):
        timestamp = parse_timestamp(item.get(field))
        if timestamp is not None:
            return timestamp
    try:
        return datetime.datetime.fromtimestamp(fp.stat().st_mtime).astimezone()
    except (ValueError, OverflowError, OSError):
        return None


def load_visible_workers(
    state_dir: Path,
    *,
    now: datetime.datetime | None = None,
    retention_days: int = COMPLETED_RETENTION_DAYS,
) -> dict[str, Any]:
    state_dir.mkdir(parents=True, exist_ok=True)
    now = (now or datetime.datetime.now()).astimezone()
    retention = datetime.timedelta(days=retention_days)
    workers: list[dict[str, Any]] = []
    counts = {"running": 0, "completed": 0, "failed": 0, "interrupted": 0}

    for fp in state_dir.glob("*.json"):
        try:
            raw = fp.read_text(encoding="utf-8")
            item = json.loads(raw)
            if not isinstance(item, dict):
                continue
        except Exception:
            continue

        status = str(item.get("status") or "")
        if status not in counts:
            continue

        if status == "completed":
            completed_at = completion_time(item, fp)
            if completed_at is not None and now - completed_at > retention:
                try:
                    fp.unlink(missing_ok=True)
                except OSError:
                    pass  # Retry on the next load, but hide the expired record now.
                continue

        # Detect crashed / killed processes so they never stay stuck as "running"
        if status == "running":
            pid = item.get("pid")
            pid_dead = False
            if isinstance(pid, int) and pid > 0:
                if not is_pid_alive(pid):
                    pid_dead = True
            else:
                # PID still 0 after >15s means startup aborted before recording PID
                started_at = parse_timestamp(item.get("startedAt"))
                if started_at is not None and now - started_at > datetime.timedelta(seconds=15):
                    pid_dead = True

            if pid_dead:
                item["status"] = "interrupted"
                item["updatedAt"] = now.isoformat(timespec="seconds")
                item["endedAt"] = item.get("endedAt") or item["updatedAt"]
                item["currentStep"] = "进程已异常中断"
                if not item.get("errorSummary"):
                    item["errorSummary"] = "检测到 Codex 执行进程已退出且未正常上报完成状态（可能被中断或异常崩溃）。"
                events = item.get("events")
                if not isinstance(events, list):
                    events = []
                events.append(
                    {
                        "time": now.strftime("%H:%M:%S"),
                        "kind": "error",
                        "summary": "检测到进程已异常中断",
                    }
                )
                item["events"] = events[-40:]
                try:
                    atomic_write_json(fp, item)
                except Exception:
                    pass
                status = "interrupted"

        counts[status] += 1
        work_dir = item.get("workDir") or ""
        project_key, project_name = derive_project_info(work_dir)

        workers.append(
            {
                "taskId": item.get("taskId") or fp.stem,
                "title": item.get("title") or fp.stem,
                "status": status,
                "mode": item.get("mode") or "write",
                "sandbox": item.get("sandbox") or "workspace-write",
                "isResume": bool(item.get("isResume", False)),
                "workDir": work_dir,
                "projectKey": project_key,
                "projectName": project_name,
                "profile": item.get("profile") or "default",
                "sessionId": item.get("sessionId") or "",
                "pid": item.get("pid") or 0,
                "startedAt": item.get("startedAt") or "",
                "updatedAt": item.get("updatedAt") or "",
                "endedAt": item.get("endedAt"),
                "exitCode": item.get("exitCode"),
                "currentStep": item.get("currentStep") or "",
                "prompt": item.get("prompt") or "",
                "events": item.get("events") if isinstance(item.get("events"), list) else [],
                "errorSummary": item.get("errorSummary") or "",
                "eventsLog": item.get("eventsLog") or "",
                "stderrLog": item.get("stderrLog") or "",
            }
        )

    # Sort: running first, then newest startedAt first
    earliest = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    workers.sort(key=lambda w: parse_timestamp(w["startedAt"]) or earliest, reverse=True)
    workers.sort(key=lambda w: w["status"] != "running")

    return {
        "workers": workers,
        "summary": {"total": len(workers), **counts},
        "serverTime": now.isoformat(timespec="seconds"),
    }


def dismiss_worker(state_dir: Path, task_id: str) -> tuple[bool, str]:
    fp = safe_task_path(state_dir, task_id)
    if fp is None or not fp.exists():
        return False, f"Task not found: {task_id}"
    try:
        item = json.loads(fp.read_text(encoding="utf-8"))
    except Exception:
        item = {}
    if item.get("status") == "running" and is_pid_alive(int(item.get("pid") or 0)):
        return False, "任务仍在运行中，请先终止后再清除。"
    try:
        fp.unlink()
        return True, f"已清除任务 {task_id}"
    except Exception as exc:
        return False, f"清除失败: {exc}"


def clear_non_running_workers(state_dir: Path) -> tuple[int, str]:
    state_dir.mkdir(parents=True, exist_ok=True)
    removed = 0
    for fp in state_dir.glob("*.json"):
        try:
            item = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        status = str(item.get("status") or "")
        if status in ("failed", "interrupted"):
            try:
                fp.unlink()
                removed += 1
            except Exception:
                pass
    return removed, f"已清除 {removed} 条失败/中断记录"


def stop_worker(state_dir: Path, task_id: str) -> tuple[bool, str]:
    fp = safe_task_path(state_dir, task_id)
    if fp is None or not fp.exists():
        return False, f"Task not found: {task_id}"
    try:
        item = json.loads(fp.read_text(encoding="utf-8"))
    except Exception as exc:
        return False, f"读取状态失败: {exc}"

    pid = int(item.get("pid") or 0)
    if pid > 0 and is_pid_alive(pid):
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=10,
                )
            else:
                os.kill(pid, 9)
        except Exception as exc:
            return False, f"终止进程失败: {exc}"

    item["status"] = "interrupted"
    item["endedAt"] = now_iso()
    item["updatedAt"] = now_iso()
    item["currentStep"] = "已手动终止"
    item["errorSummary"] = "用户已在 workers 面板手动终止该 Codex 任务。"
    events = item.get("events") if isinstance(item.get("events"), list) else []
    events.append(
        {
            "time": datetime.datetime.now().strftime("%H:%M:%S"),
            "kind": "warn",
            "summary": "已由用户手动终止进程",
        }
    )
    item["events"] = events[-40:]
    atomic_write_json(fp, item)
    return True, f"已终止任务 {task_id}"


def render_app_html() -> str:
    html = HTML_TEMPLATE_PATH.read_text(encoding="utf-8")
    sdk = SDK_PATH.read_text(encoding="utf-8")
    return html.replace("/*__MCP_EXT_APPS_SDK__*/", sdk, 1)


def build_tools_list() -> list[dict[str, Any]]:
    return [
        {
            "name": "open_workers",
            "title": "workers",
            "description": f"Open the Codex Workers monitor showing {WORKER_SCOPE}.",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            "_meta": {
                "ui": {"resourceUri": APP_URI},
                "com.google.antigravity/ui": {
                    "entrypoints": [
                        {"type": "global", "title": "workers"},
                        {"type": "aux_pane", "title": "workers"},
                    ]
                },
            },
        },
        {
            "name": "app_list_workers",
            "title": "List Codex Workers",
            "description": f"Return {WORKER_SCOPE}.",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            "_meta": {"ui": {"visibility": ["app"]}},
        },
        {
            "name": "app_dismiss_worker",
            "title": "Dismiss Completed, Failed, or Interrupted Worker",
            "description": "Remove a completed, failed, or interrupted worker record from the dashboard.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "taskId": {"type": "string", "description": "Worker task ID to dismiss."}
                },
                "required": ["taskId"],
                "additionalProperties": False,
            },
            "_meta": {"ui": {"visibility": ["app"]}},
        },
        {
            "name": "app_clear_failed_workers",
            "title": "Clear All Failed/Interrupted Workers",
            "description": "Remove all failed and interrupted worker records.",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            "_meta": {"ui": {"visibility": ["app"]}},
        },
        {
            "name": "app_stop_worker",
            "title": "Stop Running Worker",
            "description": "Terminate a running Codex CLI worker process by task ID.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "taskId": {"type": "string", "description": "Running worker task ID to terminate."}
                },
                "required": ["taskId"],
                "additionalProperties": False,
            },
            "_meta": {"ui": {"visibility": ["app"]}},
        },
    ]


def handle_request(req: dict[str, Any], state_dir: Path) -> dict[str, Any] | None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    # Notifications have no id and expect no response
    if req_id is None:
        return None

    def ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def err(code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    if method == "initialize":
        client_ver = params.get("protocolVersion")
        proto = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else "2025-06-18"
        return ok(
            {
                "protocolVersion": proto,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": SERVER_INFO,
            }
        )

    if method == "ping":
        return ok({})

    if method == "tools/list":
        return ok({"tools": build_tools_list()})

    if method == "resources/list":
        return ok(
            {
                "resources": [
                    {
                        "uri": APP_URI,
                        "name": "workers",
                        "title": "Codex Workers Monitor",
                        "description": f"Live monitor for {WORKER_SCOPE}.",
                        "mimeType": APP_MIME,
                        "_meta": {"ui": {"prefersBorder": False}},
                    }
                ]
            }
        )

    if method == "resources/templates/list":
        return ok({"resourceTemplates": []})

    if method == "resources/read":
        uri = params.get("uri")
        if uri != APP_URI:
            return err(-32602, f"Unknown resource URI: {uri}")
        try:
            html_doc = render_app_html()
        except Exception as exc:
            return err(-32603, f"Failed to load UI resource: {exc}")
        return ok(
            {
                "contents": [
                    {
                        "uri": APP_URI,
                        "mimeType": APP_MIME,
                        "text": html_doc,
                        "_meta": {"ui": {"prefersBorder": False}},
                    }
                ]
            }
        )

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}

        if name in ("open_workers", "app_list_workers"):
            snapshot = load_visible_workers(state_dir)
            s = snapshot["summary"]
            summary_text = (
                f"Codex workers: {s['running']} running, {s['completed']} completed, "
                f"{s['failed']} failed, {s['interrupted']} interrupted."
            )
            return ok(
                {
                    "content": [{"type": "text", "text": summary_text}],
                    "structuredContent": snapshot,
                }
            )

        if name == "app_dismiss_worker":
            task_id = str(args.get("taskId") or "")
            success, msg = dismiss_worker(state_dir, task_id)
            snapshot = load_visible_workers(state_dir)
            snapshot["notice"] = msg
            return ok(
                {
                    "isError": not success,
                    "content": [{"type": "text", "text": msg}],
                    "structuredContent": snapshot,
                }
            )

        if name == "app_clear_failed_workers":
            _, msg = clear_non_running_workers(state_dir)
            snapshot = load_visible_workers(state_dir)
            snapshot["notice"] = msg
            return ok(
                {
                    "content": [{"type": "text", "text": msg}],
                    "structuredContent": snapshot,
                }
            )

        if name == "app_stop_worker":
            task_id = str(args.get("taskId") or "")
            success, msg = stop_worker(state_dir, task_id)
            snapshot = load_visible_workers(state_dir)
            snapshot["notice"] = msg
            return ok(
                {
                    "isError": not success,
                    "content": [{"type": "text", "text": msg}],
                    "structuredContent": snapshot,
                }
            )

        return err(-32601, f"Unknown tool: {name}")

    return err(-32601, f"Method not found: {method}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Codex Orchestrator Workers MCP App Server")
    parser.add_argument(
        "--state-dir",
        default=str(BASE_DIR.parent / "state" / "workers"),
        help="Directory holding worker task JSON files.",
    )
    args = parser.parse_args()
    state_dir = Path(args.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)

    # Ensure UTF-8 binary-safe line I/O on Windows
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer

    while True:
        raw_line = stdin.readline()
        if not raw_line:
            break
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            stdout.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
            stdout.flush()
            continue

        try:
            resp = handle_request(req, state_dir)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            resp = (
                {
                    "jsonrpc": "2.0",
                    "id": req.get("id"),
                    "error": {"code": -32603, "message": f"Internal error: {exc}"},
                }
                if req.get("id") is not None
                else None
            )

        if resp is not None:
            stdout.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
            stdout.flush()


if __name__ == "__main__":
    main()
