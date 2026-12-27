param(
    [Parameter(Mandatory = $true)]
    [string]$WorkDir,

    [string]$TaskFile = "",

    [string]$Prompt = "",

    [ValidateSet("write", "readonly")]
    [string]$Mode = "write",

    [string]$Profile = "",

    [string]$Model = "",

    [string]$SessionId = "",

    [string]$Title = "",

    [string]$OutDir = "",

    [string]$StateDir = "",

    [switch]$SkipGitRepoCheck,

    [switch]$Worktree,

    [switch]$StrictConfig
)

$ErrorActionPreference = "Stop"
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = $utf8NoBom

# Resolve prompt content as UTF-8 string
$resolvedTaskFile = ""
if (-not [string]::IsNullOrWhiteSpace($TaskFile)) {
    if (-not (Test-Path -LiteralPath $TaskFile)) {
        Write-Error "TaskFile not found: $TaskFile"
        exit 2
    }
    $resolvedTaskFile = (Resolve-Path -LiteralPath $TaskFile).Path
    $promptText = [System.IO.File]::ReadAllText($resolvedTaskFile, $utf8NoBom)
} elseif (-not [string]::IsNullOrWhiteSpace($Prompt)) {
    $promptText = $Prompt
} else {
    Write-Error "Either -TaskFile or -Prompt must be provided."
    exit 2
}

if (-not (Test-Path -LiteralPath $WorkDir)) {
    Write-Error "WorkDir not found: $WorkDir"
    exit 2
}
$resolvedWorkDir = (Resolve-Path -LiteralPath $WorkDir).Path

# Resolve codex executable
$codexCmd = Get-Command codex -ErrorAction SilentlyContinue
if (-not $codexCmd) {
    Write-Error "codex executable not found in PATH."
    exit 2
}
$codexExe = $codexCmd.Source

# Derive clean task title if not explicitly supplied
if ([string]::IsNullOrWhiteSpace($Title)) {
    foreach ($ln in ($promptText -split "`r?`n")) {
        $t = $ln.Trim()
        if ($t.Length -gt 0) {
            $t = ($t -replace '^#+\s*', '').Trim()
            if ($t.Length -gt 80) { $t = $t.Substring(0, 80) + "..." }
            $Title = $t
            break
        }
    }
    if ([string]::IsNullOrWhiteSpace($Title)) {
        $Title = if ($resolvedTaskFile) { [System.IO.Path]::GetFileNameWithoutExtension($resolvedTaskFile) } else { "Codex Worker Task" }
    }
}

$stamp = Get-Date -Format "yyyyMMdd-HHmmss-fff"
$randHex = ([guid]::NewGuid().ToString("N")).Substring(0, 6)
$taskId = "$stamp-$randHex"

# Prepare output directory outside target repo by default
if ([string]::IsNullOrWhiteSpace($OutDir)) {
    $OutDir = Join-Path $env:TEMP ("codex-dispatch\" + $taskId)
}
New-Item -ItemType Directory -Path $OutDir -Force | Out-Null

$lastMsgFile = Join-Path $OutDir "last_message.md"
$eventsFile = Join-Path $OutDir "events.jsonl"
$stderrFile = Join-Path $OutDir "stderr.log"

# Shared state directory read by the `workers` MCP App UI
if ([string]::IsNullOrWhiteSpace($StateDir)) {
    $pluginRoot = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $PSScriptRoot))
    $StateDir = Join-Path $pluginRoot "state\workers"
}
New-Item -ItemType Directory -Path $StateDir -Force | Out-Null
$stateFile = Join-Path $StateDir ($taskId + ".json")

function Write-WorkerState {
    param([hashtable]$State)
    try {
        $State["updatedAt"] = (Get-Date).ToString("o")
        $json = $State | ConvertTo-Json -Depth 8
        $tmpFile = $stateFile + ".tmp"
        [System.IO.File]::WriteAllText($tmpFile, $json, $utf8NoBom)
        Move-Item -LiteralPath $tmpFile -Destination $stateFile -Force
    } catch {
        # State tracking is best-effort and must not abort codex execution
    }
}

function Add-WorkerEvent {
    param(
        [hashtable]$State,
        [string]$Kind,
        [string]$Summary
    )
    if ([string]::IsNullOrWhiteSpace($Summary)) { return }
    if ($Summary.Length -gt 240) { $Summary = $Summary.Substring(0, 240) + "..." }
    $evt = @{
        time    = (Get-Date).ToString("HH:mm:ss")
        kind    = $Kind
        summary = $Summary
    }
    $arr = New-Object System.Collections.ArrayList
    if ($null -ne $State["events"]) {
        foreach ($existing in $State["events"]) { [void]$arr.Add($existing) }
    }
    [void]$arr.Add($evt)
    if ($arr.Count -gt 40) {
        $arr.RemoveRange(0, $arr.Count - 40)
    }
    $State["events"] = $arr.ToArray()
}

$isResume = -not [string]::IsNullOrWhiteSpace($SessionId)
$sandboxValue = if ($Mode -eq "readonly") { "read-only" } else { "workspace-write" }
$profileLabel = if ([string]::IsNullOrWhiteSpace($Profile)) { "default" } else { $Profile.Trim() }

$workerState = @{
    taskId          = $taskId
    title           = $Title
    status          = "running"
    mode            = $Mode
    sandbox         = $sandboxValue
    isResume        = $isResume
    workDir         = $resolvedWorkDir
    profile         = $profileLabel
    sessionId       = $SessionId
    pid             = 0
    startedAt       = (Get-Date).ToString("o")
    updatedAt       = (Get-Date).ToString("o")
    endedAt         = $null
    exitCode        = $null
    currentStep     = if ($isResume) { "正在续接会话..." } else { "正在启动 Codex..." }
    prompt          = $promptText
    events          = @()
    errorSummary    = ""
    eventsLog       = $eventsFile
    stderrLog       = $stderrFile
    lastMessageFile = $lastMsgFile
}

$startSummary = if ($isResume) { "续聊返工启动 (Session: $SessionId)" } else { "派发新任务 ($Mode / $profileLabel)" }
Add-WorkerEvent -State $workerState -Kind "info" -Summary $startSummary
Write-WorkerState -State $workerState

function Quote-WinArg {
    param([string]$Arg)
    if ($Arg -eq "") { return '""' }
    if ($Arg -notmatch '[\s"]') { return $Arg }
    $escaped = $Arg -replace '(\\*)"', '$1$1\"'
    $escaped = $escaped -replace '(\\+)$', '$1$1'
    return '"' + $escaped + '"'
}

$argList = New-Object System.Collections.Generic.List[string]
$argList.Add("exec")
if (-not [string]::IsNullOrWhiteSpace($Profile)) {
    $argList.Add("-p")
    $argList.Add($Profile.Trim())
}
$argList.Add("-C")
$argList.Add($resolvedWorkDir)
$argList.Add("-s")
$argList.Add($sandboxValue)
if (-not [string]::IsNullOrWhiteSpace($Model)) {
    $argList.Add("-m")
    $argList.Add($Model)
}

if ($isResume) {
    $argList.Add("resume")
    if ($SkipGitRepoCheck) { $argList.Add("--skip-git-repo-check") }
    if ($Worktree) { $argList.Add("--worktree") }
    if ($StrictConfig) { $argList.Add("--strict-config") }
    $argList.Add("--json")
    $argList.Add("-o")
    $argList.Add($lastMsgFile)
    $argList.Add($SessionId)
    $argList.Add("-")
} else {
    if ($SkipGitRepoCheck) { $argList.Add("--skip-git-repo-check") }
    if ($Worktree) { $argList.Add("--worktree") }
    if ($StrictConfig) { $argList.Add("--strict-config") }
    $argList.Add("--color")
    $argList.Add("never")
    $argList.Add("--json")
    $argList.Add("-o")
    $argList.Add($lastMsgFile)
    $argList.Add("-")
}

$argString = ($argList | ForEach-Object { Quote-WinArg $_ }) -join " "

$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = $codexExe
$psi.Arguments = $argString
$psi.WorkingDirectory = $resolvedWorkDir
$psi.UseShellExecute = $false
$psi.RedirectStandardInput = $true
$psi.RedirectStandardOutput = $true
$psi.RedirectStandardError = $true
$psi.StandardOutputEncoding = $utf8NoBom
$psi.StandardErrorEncoding = $utf8NoBom

$proc = New-Object System.Diagnostics.Process
$proc.StartInfo = $psi

$detectedSessionId = $SessionId
$stderrContent = ""
$exitCode = 1
$eventsWriter = $null

try {
    [void]$proc.Start()
    $workerState["pid"] = $proc.Id
    $workerState["currentStep"] = "Codex 已启动，等待响应..."
    Write-WorkerState -State $workerState

    # Drain stderr asynchronously so pipes never deadlock
    $stderrTask = $proc.StandardError.ReadToEndAsync()

    # Feed UTF-8 prompt bytes directly to stdin and close stdin
    $utf8Bytes = $utf8NoBom.GetBytes($promptText)
    $proc.StandardInput.BaseStream.Write($utf8Bytes, 0, $utf8Bytes.Length)
    $proc.StandardInput.BaseStream.Flush()
    $proc.StandardInput.Close()

    # Stream stdout JSONL line-by-line to update live status in real time
    $eventsWriter = New-Object System.IO.StreamWriter($eventsFile, $false, $utf8NoBom)
    $eventsWriter.AutoFlush = $true

    while ($null -ne ($line = $proc.StandardOutput.ReadLine())) {
        $eventsWriter.WriteLine($line)
        $trimmed = $line.Trim()
        if (-not $trimmed.StartsWith("{")) { continue }

        try {
            $obj = $trimmed | ConvertFrom-Json
            $changed = $false

            if ([string]::IsNullOrWhiteSpace($detectedSessionId)) {
                if ($obj.thread_id) { $detectedSessionId = [string]$obj.thread_id }
                elseif ($obj.session_id) { $detectedSessionId = [string]$obj.session_id }
                elseif ($obj.thread -and $obj.thread.id) { $detectedSessionId = [string]$obj.thread.id }
                if (-not [string]::IsNullOrWhiteSpace($detectedSessionId)) {
                    $workerState["sessionId"] = $detectedSessionId
                    $changed = $true
                }
            }

            $evtType = [string]$obj.type
            switch ($evtType) {
                "thread.started" {
                    $workerState["currentStep"] = "会话已建立，开始分析任务..."
                    Add-WorkerEvent -State $workerState -Kind "info" -Summary "会话建立 ($detectedSessionId)"
                    $changed = $true
                }
                "turn.started" {
                    $workerState["currentStep"] = "思考与规划中..."
                    $changed = $true
                }
                "item.started" {
                    if ($obj.item) {
                        $itemType = [string]$obj.item.type
                        if ($itemType -eq "command_execution" -and $obj.item.command) {
                            $cmdStr = ([string]$obj.item.command) -replace '\s+', ' '
                            if ($cmdStr.Length -gt 120) { $cmdStr = $cmdStr.Substring(0, 120) + "..." }
                            $workerState["currentStep"] = "执行命令: $cmdStr"
                            Add-WorkerEvent -State $workerState -Kind "command" -Summary "运行: $cmdStr"
                            $changed = $true
                        } elseif ($itemType -eq "file_change") {
                            $workerState["currentStep"] = "正在修改文件..."
                            $changed = $true
                        } elseif ($itemType -eq "mcp_tool_call" -or $itemType -eq "tool_call") {
                            $tName = if ($obj.item.tool) { [string]$obj.item.tool } elseif ($obj.item.name) { [string]$obj.item.name } else { "tool" }
                            $workerState["currentStep"] = "调用工具: $tName"
                            Add-WorkerEvent -State $workerState -Kind "tool" -Summary "调用工具: $tName"
                            $changed = $true
                        }
                    }
                }
                "item.completed" {
                    if ($obj.item) {
                        $itemType = [string]$obj.item.type
                        if ($itemType -eq "command_execution") {
                            $cmdStr = ([string]$obj.item.command) -replace '\s+', ' '
                            if ($cmdStr.Length -gt 100) { $cmdStr = $cmdStr.Substring(0, 100) + "..." }
                            $cExit = $obj.item.exit_code
                            $cKind = if ($null -ne $cExit -and $cExit -ne 0) { "warn" } else { "command" }
                            $exitTag = if ($null -ne $cExit) { " (exit=$cExit)" } else { "" }
                            Add-WorkerEvent -State $workerState -Kind $cKind -Summary "完成命令${exitTag}: $cmdStr"
                            $workerState["currentStep"] = "分析命令输出中..."
                            $changed = $true
                        } elseif ($itemType -eq "file_change") {
                            $paths = @()
                            if ($obj.item.changes) {
                                foreach ($ch in $obj.item.changes) {
                                    if ($ch.path) { $paths += [string]$ch.path }
                                }
                            }
                            $pSummary = if ($paths.Count -gt 0) { "修改文件: " + ($paths -join ", ") } else { "已完成文件变更" }
                            Add-WorkerEvent -State $workerState -Kind "file" -Summary $pSummary
                            $workerState["currentStep"] = $pSummary
                            $changed = $true
                        } elseif ($itemType -eq "reasoning" -and $obj.item.text) {
                            $rText = ([string]$obj.item.text) -replace '\s+', ' '
                            if ($rText.Length -gt 120) { $rText = $rText.Substring(0, 120) + "..." }
                            $workerState["currentStep"] = "推理: $rText"
                            $changed = $true
                        } elseif ($itemType -eq "agent_message" -and $obj.item.text) {
                            $mText = ([string]$obj.item.text) -replace '\s+', ' '
                            if ($mText.Length -gt 140) { $mText = $mText.Substring(0, 140) + "..." }
                            Add-WorkerEvent -State $workerState -Kind "message" -Summary $mText
                            $workerState["currentStep"] = "整理最终回复..."
                            $changed = $true
                        } elseif ($itemType -eq "error" -and $obj.item.message) {
                            $errMsg = [string]$obj.item.message
                            $workerState["errorSummary"] = $errMsg
                            Add-WorkerEvent -State $workerState -Kind "error" -Summary $errMsg
                            $changed = $true
                        }
                    }
                }
                "turn.failed" {
                    $errMsg = if ($obj.error -and $obj.error.message) { [string]$obj.error.message } else { "Codex 执行失败" }
                    $workerState["errorSummary"] = $errMsg
                    $workerState["currentStep"] = "执行失败: $errMsg"
                    Add-WorkerEvent -State $workerState -Kind "error" -Summary $errMsg
                    $changed = $true
                }
                "error" {
                    $errMsg = if ($obj.message) { [string]$obj.message } else { "Codex 返回错误" }
                    $workerState["errorSummary"] = $errMsg
                    Add-WorkerEvent -State $workerState -Kind "error" -Summary $errMsg
                    $changed = $true
                }
            }

            if ($changed) {
                Write-WorkerState -State $workerState
            }
        } catch {
            # Ignore malformed JSONL lines
        }
    }

    $proc.WaitForExit()
    $stderrContent = $stderrTask.GetAwaiter().GetResult()
    $exitCode = $proc.ExitCode
} catch {
    $workerState["status"] = "failed"
    $workerState["endedAt"] = (Get-Date).ToString("o")
    $workerState["exitCode"] = 1
    $workerState["errorSummary"] = $_.Exception.Message
    $workerState["currentStep"] = "调度异常: $($_.Exception.Message)"
    Add-WorkerEvent -State $workerState -Kind "error" -Summary $_.Exception.Message
    Write-WorkerState -State $workerState
    throw
} finally {
    if ($null -ne $eventsWriter) {
        $eventsWriter.Dispose()
    }
}

[System.IO.File]::WriteAllText($stderrFile, $stderrContent, $utf8NoBom)

# Update final state: completed tasks will be hidden from the `workers` dashboard;
# failed tasks remain visible with error details until dismissed by the user.
$workerState["endedAt"] = (Get-Date).ToString("o")
$workerState["exitCode"] = $exitCode
if ($exitCode -eq 0) {
    $workerState["status"] = "completed"
    $workerState["currentStep"] = "已完成"
    Add-WorkerEvent -State $workerState -Kind "done" -Summary "任务执行成功"
} else {
    $workerState["status"] = "failed"
    $workerState["currentStep"] = "执行失败 (exit_code=$exitCode)"
    if ([string]::IsNullOrWhiteSpace($workerState["errorSummary"]) -and -not [string]::IsNullOrWhiteSpace($stderrContent)) {
        $errLines = @($stderrContent -split "`r?`n" | Where-Object { $_.Trim().Length -gt 0 })
        $tailStart = [Math]::Max(0, $errLines.Length - 8)
        $workerState["errorSummary"] = ($errLines[$tailStart..($errLines.Length - 1)] -join "`n")
    }
    Add-WorkerEvent -State $workerState -Kind "error" -Summary "退出码 $exitCode"
}
Write-WorkerState -State $workerState

$statusText = if ($exitCode -eq 0) { "OK" } else { "FAILED (exit_code=$exitCode)" }
Write-Output "STATUS: $statusText"
Write-Output "TASK_ID: $taskId"
Write-Output "SESSION_ID: $detectedSessionId"
Write-Output "EVENTS_LOG: $eventsFile"
Write-Output "STDERR_LOG: $stderrFile"
Write-Output "LAST_MESSAGE_FILE: $lastMsgFile"
Write-Output "--- CODEX REPLY ---"

if (Test-Path -LiteralPath $lastMsgFile) {
    $replyText = [System.IO.File]::ReadAllText($lastMsgFile, $utf8NoBom)
    Write-Output $replyText
} else {
    Write-Output "(No last_message.md generated)"
}

if ($exitCode -ne 0 -or -not (Test-Path -LiteralPath $lastMsgFile)) {
    Write-Output "--- STDERR TAIL ---"
    $errLines = @($stderrContent -split "`r?`n")
    $tailStart = [Math]::Max(0, $errLines.Length - 40)
    $errLines[$tailStart..($errLines.Length - 1)] -join "`n" | Write-Output
}

exit $exitCode
