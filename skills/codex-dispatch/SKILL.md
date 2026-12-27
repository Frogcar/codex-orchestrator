---
name: codex-dispatch
description: >-
  Dispatch atomic coding, refactoring, test, or review tasks to the local Codex CLI
  (`codex exec` / `codex exec resume`) with live progress tracking in the workers
  dashboard. Use whenever delegating implementation work to Codex CLI or sending
  targeted rework after review.
---

# Codex CLI Dispatch SOP

Use the bundled cross-platform Python dispatcher [dispatch.py](./scripts/dispatch.py) (works on Windows, macOS, and Linux) to send task specs to Codex CLI cleanly over UTF-8 stdin while streaming live status to the `workers` dashboard. A Windows PowerShell equivalent [dispatch.ps1](./scripts/dispatch.ps1) is also bundled for compatibility.

Resolve the script path relative to this `SKILL.md` file's directory (`<SKILL_DIR>/scripts/dispatch.py`).

## 1. Prepare a Task Spec File

Write a concise UTF-8 Markdown task file to a temporary location (e.g. system temp dir or the conversation `scratch/` dir — never leave untracked task files inside the target Git repo).

Include:
- **目标**：一句话说清本次原子任务的精确结果。
- **上下文与参考文件**：相关文件路径、关键接口/数据结构与约束。
- **改动边界**：允许修改/新增的文件范围，以及禁止修改的部分。
- **实现与验证**：核心逻辑、边界条件、以及必须执行的测试/检查命令。
- **回执格式**：要求 Codex 完成后简洁汇报：改动文件列表、执行的验证命令与结果、潜在风险。

## 2. Dispatch a New Atomic Task

Run `dispatch.py` with Python 3 (`python` on Windows, `python3` or `python` on macOS/Linux):

```bash
python "<SKILL_DIR>/scripts/dispatch.py" \
  --work-dir "<PROJECT_ABS_PATH>" \
  --task-file "<TASK_MD_ABS_PATH>" \
  --mode write
```

Windows PowerShell fallback (`dispatch.ps1`):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "<SKILL_DIR>\scripts\dispatch.ps1" `
  -WorkDir "<PROJECT_ABS_PATH>" `
  -TaskFile "<TASK_MD_ABS_PATH>" `
  -Mode write
```

Options:
- `--mode write` / `-Mode write` (default): `workspace-write` sandbox for implementation tasks.
- `--mode readonly` / `-Mode readonly`: `read-only` sandbox for analysis, audit, or second-opinion review.
- `--profile <name>` / `-Profile <name>` (optional): pass `-p <name>` to Codex CLI (e.g. `worker`, see `examples/worker.config.toml`). Omitted by default so the user's default Codex CLI config works out of the box.
- `--model <model>` / `-Model <model>` (optional): override the Codex CLI model for this task.
- `--worktree` / `-Worktree`: isolate risky refactors in a Codex-managed Git worktree.
- `--skip-git-repo-check` / `-SkipGitRepoCheck`: only when the target directory is not a Git repo.

> Note: Coding tasks often take 1–10 minutes. Give `run_command` a reasonable `NotificationTimeoutSeconds` (e.g. 180–300) and wait for completion rather than polling.

## 3. Targeted Rework (Resume Existing Session)

When independent review (`git diff` + verification commands) finds issues on the task Codex just executed, write a focused rework spec (exact file, line/symbol, failure output, expected fix) and resume the same session using the `SESSION_ID` returned in Step 2:

```bash
python "<SKILL_DIR>/scripts/dispatch.py" \
  --work-dir "<PROJECT_ABS_PATH>" \
  --task-file "<REWORK_MD_ABS_PATH>" \
  --session-id "<SESSION_ID>" \
  --mode write
```

- Start a **fresh session** (omit `--session-id`) for every new atomic task to prevent context pollution.
- Reuse `--session-id` **only** for rework on the same atomic task.

## 4. Independent Verification (Mandatory)

After the dispatcher returns:
1. Read the concise `CODEX REPLY` (inspect `EVENTS_LOG` only if debugging a failure).
2. Inspect `git status` and `git diff` in `<PROJECT_ABS_PATH>` to verify scope and code quality.
3. Independently run the required test/lint/build commands — never accept a verbal "done" without command evidence.
