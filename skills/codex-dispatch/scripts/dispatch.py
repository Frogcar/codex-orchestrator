#!/usr/bin/env python3
"""Cross-platform zero-dependency dispatcher for Codex CLI (`codex exec` / `resume`).

Streams JSONL events from Codex CLI into the shared `state/workers/` directory
consumed by the `codex-orchestrator` MCP App dashboard, while feeding task specs
over UTF-8 stdin to avoid shell escaping and encoding issues on Windows/macOS/Linux.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any


def now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def now_hms() -> str:
    return datetime.datetime.now().strftime("%H:%M:%S")


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        # State tracking is best-effort and must not abort Codex execution.
        pass


def derive_title(prompt_text: str, task_file: Path | None) -> str:
    for raw_line in prompt_text.splitlines():
        trimmed = raw_line.strip()
        if trimmed:
            cleaned = re.sub(r"^#+\s*", "", trimmed).strip()
            if len(cleaned) > 80:
                cleaned = cleaned[:80] + "..."
            if cleaned:
                return cleaned
    if task_file is not None:
        return task_file.stem
    return "Codex Worker Task"


def add_worker_event(state: dict[str, Any], kind: str, summary: str) -> None:
    if not summary or not summary.strip():
        return
    text = summary.strip()
    if len(text) > 240:
        text = text[:240] + "..."
    events = state.get("events")
    if not isinstance(events, list):
        events = []
    events.append({"time": now_hms(), "kind": kind, "summary": text})
    state["events"] = events[-40:]


def write_worker_state(state_file: Path, state: dict[str, Any]) -> None:
    state["updatedAt"] = now_iso()
    atomic_write_json(state_file, state)


def build_codex_args(
    codex_exe: str,
    work_dir: Path,
    sandbox_value: str,
    profile: str,
    model: str,
    session_id: str,
    last_msg_file: Path,
    skip_git_repo_check: bool,
    worktree: bool,
    strict_config: bool,
) -> list[str]:
    args: list[str] = [codex_exe, "exec"]
    if profile:
        args.extend(["-p", profile])
    args.extend(["-C", str(work_dir), "-s", sandbox_value])
    if model:
        args.extend(["-m", model])

    if session_id:
        args.append("resume")
        if skip_git_repo_check:
            args.append("--skip-git-repo-check")
        if worktree:
            args.append("--worktree")
        if strict_config:
            args.append("--strict-config")
        args.extend(["--json", "-o", str(last_msg_file), session_id, "-"])
    else:
        if skip_git_repo_check:
            args.append("--skip-git-repo-check")
        if worktree:
            args.append("--worktree")
        if strict_config:
            args.append("--strict-config")
        args.extend(["--color", "never", "--json", "-o", str(last_msg_file), "-"])

    return args


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Dispatch an atomic coding/review task to local Codex CLI."
    )
    parser.add_argument(
        "--work-dir",
        "-C",
        required=True,
        help="Target workspace directory for Codex CLI.",
    )
    parser.add_argument(
        "--task-file",
        default="",
        help="Path to UTF-8 Markdown task spec file.",
    )
    parser.add_argument(
        "--prompt",
        default="",
        help="Inline prompt text (alternative to --task-file).",
    )
    parser.add_argument(
        "--mode",
        choices=("write", "readonly"),
        default="write",
        help="Sandbox mode: 'write' (workspace-write) or 'readonly' (read-only).",
    )
    parser.add_argument(
        "--profile",
        default="",
        help="Optional Codex CLI profile name (passed as `-p <profile>`). Omit to use default config.",
    )
    parser.add_argument(
        "--model",
        default="",
        help="Optional model override (passed as `-m <model>`).",
    )
    parser.add_argument(
        "--session-id",
        default="",
        help="Existing Codex session/thread ID to resume for targeted rework.",
    )
    parser.add_argument(
        "--title",
        default="",
        help="Optional display title for the workers monitor.",
    )
    parser.add_argument(
        "--out-dir",
        default="",
        help="Directory for events.jsonl, stderr.log, and last_message.md.",
    )
    parser.add_argument(
        "--state-dir",
        default="",
        help="Directory for shared worker state JSON files (defaults to <plugin_root>/state/workers).",
    )
    parser.add_argument(
        "--skip-git-repo-check",
        action="store_true",
        help="Pass --skip-git-repo-check to Codex CLI.",
    )
    parser.add_argument(
        "--worktree",
        action="store_true",
        help="Isolate edits in a Codex-managed Git worktree.",
    )
    parser.add_argument(
        "--strict-config",
        action="store_true",
        help="Pass --strict-config to Codex CLI.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    # Ensure UTF-8 console output on Windows
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    args = parse_args(argv)

    task_file_path: Path | None = None
    if args.task_file and args.task_file.strip():
        candidate = Path(args.task_file).expanduser()
        if not candidate.is_file():
            print(f"Error: TaskFile not found: {args.task_file}", file=sys.stderr)
            return 2
        task_file_path = candidate.resolve()
        prompt_text = task_file_path.read_text(encoding="utf-8")
    elif args.prompt and args.prompt.strip():
        prompt_text = args.prompt
    else:
        print("Error: Either --task-file or --prompt must be provided.", file=sys.stderr)
        return 2

    work_dir = Path(args.work_dir).expanduser()
    if not work_dir.exists():
        print(f"Error: WorkDir not found: {args.work_dir}", file=sys.stderr)
        return 2
    work_dir = work_dir.resolve()

    codex_exe = shutil.which("codex")
    if not codex_exe:
        print("Error: codex executable not found in PATH.", file=sys.stderr)
        return 2

    title = args.title.strip() if args.title else derive_title(prompt_text, task_file_path)

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:19]
    rand_hex = uuid.uuid4().hex[:6]
    task_id = f"{stamp}-{rand_hex}"

    if args.out_dir and args.out_dir.strip():
        out_dir = Path(args.out_dir).expanduser().resolve()
    else:
        out_dir = Path(tempfile.gettempdir()) / "codex-dispatch" / task_id
    out_dir.mkdir(parents=True, exist_ok=True)

    last_msg_file = out_dir / "last_message.md"
    events_file = out_dir / "events.jsonl"
    stderr_file = out_dir / "stderr.log"

    # Shared state directory read by the `workers` MCP App UI:
    # <plugin_root>/skills/codex-dispatch/scripts/dispatch.py -> parents[3] is <plugin_root>
    if args.state_dir and args.state_dir.strip():
        state_dir = Path(args.state_dir).expanduser().resolve()
    else:
        plugin_root = Path(__file__).resolve().parents[3]
        state_dir = plugin_root / "state" / "workers"
    state_dir.mkdir(parents=True, exist_ok=True)
    state_file = state_dir / f"{task_id}.json"

    profile = args.profile.strip()
    model = args.model.strip()
    session_id = args.session_id.strip()
    is_resume = bool(session_id)
    sandbox_value = "read-only" if args.mode == "readonly" else "workspace-write"
    profile_label = profile or "default"

    worker_state: dict[str, Any] = {
        "taskId": task_id,
        "title": title,
        "status": "running",
        "mode": args.mode,
        "sandbox": sandbox_value,
        "isResume": is_resume,
        "workDir": str(work_dir),
        "profile": profile_label,
        "sessionId": session_id,
        "pid": 0,
        "startedAt": now_iso(),
        "updatedAt": now_iso(),
        "endedAt": None,
        "exitCode": None,
        "currentStep": "正在续接会话..." if is_resume else "正在启动 Codex...",
        "prompt": prompt_text,
        "events": [],
        "errorSummary": "",
        "eventsLog": str(events_file),
        "stderrLog": str(stderr_file),
        "lastMessageFile": str(last_msg_file),
    }

    start_summary = (
        f"续聊返工启动 (Session: {session_id})"
        if is_resume
        else f"派发新任务 ({args.mode} / {profile_label})"
    )
    add_worker_event(worker_state, "info", start_summary)
    write_worker_state(state_file, worker_state)

    cmd = build_codex_args(
        codex_exe=codex_exe,
        work_dir=work_dir,
        sandbox_value=sandbox_value,
        profile=profile,
        model=model,
        session_id=session_id,
        last_msg_file=last_msg_file,
        skip_git_repo_check=args.skip_git_repo_check,
        worktree=args.worktree,
        strict_config=args.strict_config,
    )

    detected_session_id = session_id
    stderr_chunks: list[bytes] = []
    exit_code = 1
    proc: subprocess.Popen[bytes] | None = None

    def drain_stderr(pipe: Any) -> None:
        try:
            while True:
                chunk = pipe.read(4096)
                if not chunk:
                    break
                stderr_chunks.append(chunk)
        except Exception:
            pass

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(work_dir),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        worker_state["pid"] = proc.pid
        worker_state["currentStep"] = "Codex 已启动，等待响应..."
        write_worker_state(state_file, worker_state)

        stderr_thread = threading.Thread(
            target=drain_stderr, args=(proc.stderr,), daemon=True
        )
        stderr_thread.start()

        assert proc.stdin is not None
        try:
            proc.stdin.write(prompt_text.encode("utf-8"))
            proc.stdin.flush()
        finally:
            proc.stdin.close()

        assert proc.stdout is not None
        with events_file.open("w", encoding="utf-8", newline="\n") as events_fp:
            for raw_line in iter(proc.stdout.readline, b""):
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                events_fp.write(line + "\n")
                events_fp.flush()

                trimmed = line.strip()
                if not trimmed.startswith("{"):
                    continue

                try:
                    obj = json.loads(trimmed)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue

                changed = False

                if not detected_session_id:
                    cand = (
                        obj.get("thread_id")
                        or obj.get("session_id")
                        or (
                            obj.get("thread", {}).get("id")
                            if isinstance(obj.get("thread"), dict)
                            else None
                        )
                    )
                    if cand:
                        detected_session_id = str(cand)
                        worker_state["sessionId"] = detected_session_id
                        changed = True

                evt_type = str(obj.get("type") or "")
                item = obj.get("item") if isinstance(obj.get("item"), dict) else None

                if evt_type == "thread.started":
                    worker_state["currentStep"] = "会话已建立，开始分析任务..."
                    add_worker_event(
                        worker_state, "info", f"会话建立 ({detected_session_id})"
                    )
                    changed = True
                elif evt_type == "turn.started":
                    worker_state["currentStep"] = "思考与规划中..."
                    changed = True
                elif evt_type == "item.started" and item is not None:
                    item_type = str(item.get("type") or "")
                    if item_type == "command_execution" and item.get("command"):
                        cmd_str = re.sub(r"\s+", " ", str(item["command"])).strip()
                        if len(cmd_str) > 120:
                            cmd_str = cmd_str[:120] + "..."
                        worker_state["currentStep"] = f"执行命令: {cmd_str}"
                        add_worker_event(worker_state, "command", f"运行: {cmd_str}")
                        changed = True
                    elif item_type == "file_change":
                        worker_state["currentStep"] = "正在修改文件..."
                        changed = True
                    elif item_type in ("mcp_tool_call", "tool_call"):
                        t_name = str(item.get("tool") or item.get("name") or "tool")
                        worker_state["currentStep"] = f"调用工具: {t_name}"
                        add_worker_event(worker_state, "tool", f"调用工具: {t_name}")
                        changed = True
                elif evt_type == "item.completed" and item is not None:
                    item_type = str(item.get("type") or "")
                    if item_type == "command_execution":
                        cmd_str = re.sub(
                            r"\s+", " ", str(item.get("command") or "")
                        ).strip()
                        if len(cmd_str) > 100:
                            cmd_str = cmd_str[:100] + "..."
                        c_exit = item.get("exit_code")
                        c_kind = (
                            "warn" if c_exit is not None and c_exit != 0 else "command"
                        )
                        exit_tag = f" (exit={c_exit})" if c_exit is not None else ""
                        add_worker_event(
                            worker_state, c_kind, f"完成命令{exit_tag}: {cmd_str}"
                        )
                        worker_state["currentStep"] = "分析命令输出中..."
                        changed = True
                    elif item_type == "file_change":
                        changes = item.get("changes")
                        paths = [
                            str(ch.get("path"))
                            for ch in (changes if isinstance(changes, list) else [])
                            if isinstance(ch, dict) and ch.get("path")
                        ]
                        p_summary = (
                            f"修改文件: {', '.join(paths)}"
                            if paths
                            else "已完成文件变更"
                        )
                        add_worker_event(worker_state, "file", p_summary)
                        worker_state["currentStep"] = p_summary
                        changed = True
                    elif item_type == "reasoning" and item.get("text"):
                        r_text = re.sub(r"\s+", " ", str(item["text"])).strip()
                        if len(r_text) > 120:
                            r_text = r_text[:120] + "..."
                        worker_state["currentStep"] = f"推理: {r_text}"
                        changed = True
                    elif item_type == "agent_message" and item.get("text"):
                        m_text = re.sub(r"\s+", " ", str(item["text"])).strip()
                        if len(m_text) > 140:
                            m_text = m_text[:140] + "..."
                        add_worker_event(worker_state, "message", m_text)
                        worker_state["currentStep"] = "整理最终回复..."
                        changed = True
                    elif item_type == "error" and item.get("message"):
                        err_msg = str(item["message"])
                        worker_state["errorSummary"] = err_msg
                        add_worker_event(worker_state, "error", err_msg)
                        changed = True
                elif evt_type == "turn.failed":
                    err_obj = obj.get("error")
                    err_msg = (
                        str(err_obj.get("message"))
                        if isinstance(err_obj, dict) and err_obj.get("message")
                        else "Codex 执行失败"
                    )
                    worker_state["errorSummary"] = err_msg
                    worker_state["currentStep"] = f"执行失败: {err_msg}"
                    add_worker_event(worker_state, "error", err_msg)
                    changed = True
                elif evt_type == "error":
                    err_msg = str(obj.get("message") or "Codex 返回错误")
                    worker_state["errorSummary"] = err_msg
                    add_worker_event(worker_state, "error", err_msg)
                    changed = True

                if changed:
                    write_worker_state(state_file, worker_state)

        exit_code = proc.wait()
        stderr_thread.join(timeout=5)
    except KeyboardInterrupt:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        worker_state["status"] = "interrupted"
        worker_state["endedAt"] = now_iso()
        worker_state["exitCode"] = 130
        worker_state["errorSummary"] = "任务被用户中断 (SIGINT)。"
        worker_state["currentStep"] = "已中断"
        add_worker_event(worker_state, "warn", "收到中断信号，已终止任务")
        write_worker_state(state_file, worker_state)
        return 130
    except Exception as exc:
        worker_state["status"] = "failed"
        worker_state["endedAt"] = now_iso()
        worker_state["exitCode"] = 1
        worker_state["errorSummary"] = str(exc)
        worker_state["currentStep"] = f"调度异常: {exc}"
        add_worker_event(worker_state, "error", str(exc))
        write_worker_state(state_file, worker_state)
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    stderr_content = b"".join(stderr_chunks).decode("utf-8", errors="replace")
    stderr_file.write_text(stderr_content, encoding="utf-8")

    worker_state["endedAt"] = now_iso()
    worker_state["exitCode"] = exit_code
    if exit_code == 0:
        worker_state["status"] = "completed"
        worker_state["currentStep"] = "已完成"
        add_worker_event(worker_state, "done", "任务执行成功")
    else:
        worker_state["status"] = "failed"
        worker_state["currentStep"] = f"执行失败 (exit_code={exit_code})"
        if not worker_state["errorSummary"] and stderr_content.strip():
            non_empty = [ln for ln in stderr_content.splitlines() if ln.strip()]
            worker_state["errorSummary"] = "\n".join(non_empty[-8:])
        add_worker_event(worker_state, "error", f"退出码 {exit_code}")
    write_worker_state(state_file, worker_state)

    status_text = "OK" if exit_code == 0 else f"FAILED (exit_code={exit_code})"
    print(f"STATUS: {status_text}")
    print(f"TASK_ID: {task_id}")
    print(f"SESSION_ID: {detected_session_id}")
    print(f"EVENTS_LOG: {events_file}")
    print(f"STDERR_LOG: {stderr_file}")
    print(f"LAST_MESSAGE_FILE: {last_msg_file}")
    print("--- CODEX REPLY ---")

    if last_msg_file.is_file():
        print(last_msg_file.read_text(encoding="utf-8"))
    else:
        print("(No last_message.md generated)")

    if exit_code != 0 or not last_msg_file.is_file():
        print("--- STDERR TAIL ---")
        err_lines = stderr_content.splitlines()
        print("\n".join(err_lines[-40:]))

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
