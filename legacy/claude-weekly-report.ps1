# Claude Code Weekly Usage Report
# Weekly period: the account's own 7-day limit window, read from
# Claude Code's cached usage data; the settings below are only a
# fallback for when that cache is missing or unreadable.

$ErrorActionPreference = "Stop"

# ============================================================
# SETTINGS
# ============================================================

# Fallback weekly reset (local time). The cached reset seen on
# 2026-10-05 was Tuesday 17:29:59 Tehran time.
$ResetDayOfWeek = [System.DayOfWeek]::Tuesday
$ResetHour = 17
$ResetMinute = 30

$ClaudeProjects = Join-Path $env:USERPROFILE ".claude\projects"

# Claude Code stores the last /usage response here, including
# the exact start and end of the current 7-day limit window.
$ClaudeConfigFile = Join-Path $env:USERPROFILE ".claude.json"

# ============================================================
# DETERMINE SCRIPT / REPORT DIRECTORIES
# ============================================================

$ScriptDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path

$ReportsDirectory = Join-Path $ScriptDirectory "reports"

if (-not (Test-Path -LiteralPath $ReportsDirectory)) {
    New-Item -ItemType Directory -Path $ReportsDirectory -Force | Out-Null
}

# ============================================================
# DETERMINE CURRENT WEEKLY PERIOD
# ============================================================

$Now = Get-Date

$DaysSinceTuesday = (
    [int]$Now.DayOfWeek -
    [int]$ResetDayOfWeek +
    7
) % 7

$ThisTuesday = $Now.Date.AddDays(-$DaysSinceTuesday)

$ThisReset = $ThisTuesday.AddHours($ResetHour).AddMinutes($ResetMinute)

if ($Now -lt $ThisReset) {
    $CurrentReset = $ThisReset.AddDays(-7)
}
else {
    $CurrentReset = $ThisReset
}

$NextReset = $CurrentReset.AddDays(7)

$WindowSource = "fallback settings in the script (Claude Code usage cache not found)"

# ------------------------------------------------------------
# Prefer the real window from Claude Code's usage cache.
#
# seven_day.resets_at is the end of the current window and
# seven_day_breakdown.window_started_at its start. The cache is
# only refreshed when Claude Code fetches usage, so a cached
# reset that is already in the past is rolled forward in whole
# weeks; that assumes the reset time has not moved since.
# ------------------------------------------------------------

try {
    $ClaudeConfig = Get-Content `
        -LiteralPath $ClaudeConfigFile `
        -Raw `
        -Encoding UTF8 |
        ConvertFrom-Json

    $CachedUsage = $ClaudeConfig.cachedUsageUtilization
    $CachedResetText = [string]$CachedUsage.utilization.seven_day.resets_at
    $CachedStartText = [string]$CachedUsage.utilization.seven_day_breakdown.window_started_at

    if (-not [string]::IsNullOrEmpty($CachedResetText)) {

        $CachedReset = [DateTimeOffset]::Parse($CachedResetText).ToLocalTime().DateTime

        $CachedStart = $CachedReset.AddDays(-7)

        if (-not [string]::IsNullOrEmpty($CachedStartText)) {
            $CachedStart = [DateTimeOffset]::Parse($CachedStartText).ToLocalTime().DateTime
        }

        $WeeksRolled = 0

        while ($CachedReset -le $Now) {
            $CachedStart = $CachedReset
            $CachedReset = $CachedReset.AddDays(7)
            $WeeksRolled++
        }

        $CurrentReset = $CachedStart
        $NextReset = $CachedReset

        $FetchedAt = [DateTimeOffset]::FromUnixTimeMilliseconds(
            [long]$CachedUsage.fetchedAtMs
        ).ToLocalTime().DateTime

        $WindowSource = "Claude Code usage cache (``~\.claude.json``, fetched $($FetchedAt.ToString("yyyy-MM-dd HH:mm:ss")))"

        if ($WeeksRolled -gt 0) {
            $WindowSource += ", rolled forward $WeeksRolled week(s) because the cached reset had passed; open Claude Code to refresh it"
        }
    }
}
catch {
    Write-Warning "Could not read the weekly window from ${ClaudeConfigFile}: $($_.Exception.Message.TrimEnd(".")). Using the fallback settings."
}

# ============================================================
# WEEK FOLDER
# ============================================================

$StartLabel = $CurrentReset.ToString("yyyy-MM-dd_HHmm")
$EndLabel = $NextReset.ToString("yyyy-MM-dd_HHmm")

$WeekFolderName = "${StartLabel}_to_${EndLabel}"

$WeekDirectory = Join-Path `
    $ReportsDirectory `
    $WeekFolderName

if (-not (Test-Path -LiteralPath $WeekDirectory)) {
    New-Item `
        -ItemType Directory `
        -Path $WeekDirectory `
        -Force | Out-Null
}

# ============================================================
# OUTPUT FILES
# ============================================================

$SummaryFile = Join-Path `
    $WeekDirectory `
    "claude-weekly-summary.md"

$AllProjectsCsv = Join-Path `
    $WeekDirectory `
    "all-projects.csv"

# ============================================================
# HELPER FUNCTIONS
# ============================================================

function Format-DateTimeLocal {
    param(
        [DateTime]$DateTime
    )

    return $DateTime.ToString("yyyy-MM-dd HH:mm:ss")
}

function Format-Number {
    param(
        [long]$Number
    )

    return $Number.ToString("N0")
}

function Format-Percent {
    param(
        [double]$Ratio
    )

    return [string]::Format(
        [System.Globalization.CultureInfo]::InvariantCulture,
        "{0:P2}",
        $Ratio
    )
}

function Get-UsageValue {
    param(
        $Usage,
        [string]$PropertyName
    )

    if ($null -eq $Usage) {
        return 0
    }

    $Property = $Usage.PSObject.Properties[$PropertyName]

    if ($null -eq $Property) {
        return 0
    }

    if ($null -eq $Property.Value) {
        return 0
    }

    try {
        return [long]$Property.Value
    }
    catch {
        return 0
    }
}

function Get-SafeFileName {
    param(
        [string]$Name
    )

    $InvalidChars = [System.IO.Path]::GetInvalidFileNameChars()

    $SafeName = $Name

    foreach ($Char in $InvalidChars) {
        $SafeName = $SafeName.Replace($Char, "_")
    }

    return $SafeName
}

# ============================================================
# DETERMINE PROJECT AND SESSION FROM JSONL PATH
#
# Normal structure:
#
#   Project
#       SessionId.jsonl
#
# Subagent structure:
#
#   Project
#       SessionId
#           subagents
#               subagent.jsonl
#
# Subagent records are therefore attributed to their parent
# project and parent session, not to a fake "subagents" project.
# ============================================================

function Get-ProjectAndSession {
    param(
        [System.IO.FileInfo]$File
    )

    $Directory = $File.Directory

    if ($null -eq $Directory) {
        return $null
    }

    if ($Directory.Name -eq "subagents") {

        # subagents
        #   -> SessionId
        #       -> Project

        $SessionDirectory = $Directory.Parent

        if ($null -eq $SessionDirectory) {
            return $null
        }

        $ProjectDirectory = $SessionDirectory.Parent

        if ($null -eq $ProjectDirectory) {
            return $null
        }

        return [PSCustomObject]@{
            Project   = $ProjectDirectory.Name
            SessionId = $SessionDirectory.Name
        }
    }

    # Normal session JSONL:
    #
    # SessionId.jsonl
    #   -> Project

    return [PSCustomObject]@{
        Project   = $Directory.Name
        SessionId = $File.BaseName
    }
}

# ============================================================
# CHECK CLAUDE PROJECTS DIRECTORY
# ============================================================

if (-not (Test-Path -LiteralPath $ClaudeProjects)) {

    Write-Host ""
    Write-Host "Claude Code projects directory was not found:" -ForegroundColor Red
    Write-Host $ClaudeProjects -ForegroundColor Yellow
    Write-Host ""

    exit 1
}

# ============================================================
# FIND JSONL FILES
# ============================================================

$JsonlFiles = Get-ChildItem `
    -LiteralPath $ClaudeProjects `
    -Filter "*.jsonl" `
    -File `
    -Recurse `
    -ErrorAction SilentlyContinue

# ============================================================
# DATA COLLECTION
# ============================================================

# ============================================================
# ONE RECORD PER API RESPONSE
#
# Claude Code writes one JSONL line per content block of an
# assistant message, and every one of those lines repeats the
# usage of the whole message. Early lines can carry a partial
# output_tokens count while the message is still streaming.
#
# Lines are therefore merged by message.id (plus requestId when
# present), keeping the largest value of each token field and
# the earliest timestamp. Summing raw lines instead would count
# the same response many times over.
# ============================================================

$RecordsByKey = New-Object 'System.Collections.Generic.Dictionary[string,object]'
$Records = New-Object System.Collections.Generic.List[object]

$FilesScanned = 0
$LinesScanned = 0
$LinesInPeriod = 0
$UsageLinesInPeriod = 0

foreach ($File in $JsonlFiles) {

    $FilesScanned++

    try {
        $Lines = Get-Content `
            -LiteralPath $File.FullName `
            -Encoding UTF8
    }
    catch {
        Write-Warning "Could not read: $($File.FullName)"
        continue
    }

    # Determine the real project/session from the file path.
    $ProjectInfo = Get-ProjectAndSession -File $File

    if ($null -eq $ProjectInfo) {
        continue
    }

    $Project = $ProjectInfo.Project
    $SessionId = $ProjectInfo.SessionId

    foreach ($Line in $Lines) {

        $LinesScanned++

        if ([string]::IsNullOrWhiteSpace($Line)) {
            continue
        }

        try {
            $Object = $Line | ConvertFrom-Json
        }
        catch {
            continue
        }

        if ($null -eq $Object.timestamp) {
            continue
        }

        try {
            $Timestamp = [DateTimeOffset]::Parse(
                [string]$Object.timestamp
            ).ToLocalTime().DateTime
        }
        catch {
            continue
        }

        if ($Timestamp -lt $CurrentReset) {
            continue
        }

        if ($Timestamp -ge $NextReset) {
            continue
        }

        $LinesInPeriod++

        $Usage = $Object.message.usage

        if ($null -eq $Usage) {
            continue
        }

        $InputTokens = Get-UsageValue `
            -Usage $Usage `
            -PropertyName "input_tokens"

        $OutputTokens = Get-UsageValue `
            -Usage $Usage `
            -PropertyName "output_tokens"

        $CacheCreationTokens = Get-UsageValue `
            -Usage $Usage `
            -PropertyName "cache_creation_input_tokens"

        $CacheReadTokens = Get-UsageValue `
            -Usage $Usage `
            -PropertyName "cache_read_input_tokens"

        $UsageLinesInPeriod++

        $MessageId = [string]$Object.message.id

        $RecordKey = $null

        if (-not [string]::IsNullOrEmpty($MessageId)) {
            $RecordKey = "$MessageId|$([string]$Object.requestId)"
        }

        if ($null -ne $RecordKey -and $RecordsByKey.ContainsKey($RecordKey)) {

            $Existing = $RecordsByKey[$RecordKey]

            if ($Timestamp -lt $Existing.Timestamp) {
                $Existing.Timestamp = $Timestamp
            }

            $Existing.InputTokens = [Math]::Max([long]$Existing.InputTokens, [long]$InputTokens)
            $Existing.OutputTokens = [Math]::Max([long]$Existing.OutputTokens, [long]$OutputTokens)
            $Existing.CacheCreationTokens = [Math]::Max([long]$Existing.CacheCreationTokens, [long]$CacheCreationTokens)
            $Existing.CacheReadTokens = [Math]::Max([long]$Existing.CacheReadTokens, [long]$CacheReadTokens)

            continue
        }

        $Record = [PSCustomObject]@{
            Timestamp            = $Timestamp
            Project              = $Project
            SessionId            = $SessionId
            InputTokens          = $InputTokens
            OutputTokens         = $OutputTokens
            CacheCreationTokens  = $CacheCreationTokens
            CacheReadTokens      = $CacheReadTokens
            TotalTokens          = 0
            SourceFile           = $File.FullName
        }

        if ($null -ne $RecordKey) {
            $RecordsByKey[$RecordKey] = $Record
        }

        $Records.Add($Record)
    }
}

# Totals are computed only after merging, so each record's
# total reflects the final (largest) value of every field.
foreach ($Record in $Records) {
    $Record.TotalTokens =
        $Record.InputTokens +
        $Record.OutputTokens +
        $Record.CacheCreationTokens +
        $Record.CacheReadTokens
}

$DuplicateUsageLines = $UsageLinesInPeriod - $Records.Count

# ============================================================
# REMOVE OLD CSV FILES
#
# This ensures that running the report again replaces the
# previous files for the same weekly period.
# ============================================================

Get-ChildItem `
    -LiteralPath $WeekDirectory `
    -Filter "*.csv" `
    -File `
    -ErrorAction SilentlyContinue |
    Remove-Item -Force

# ============================================================
# OVERALL TOTALS
# ============================================================

$OverallInput = ($Records |
    Measure-Object -Property InputTokens -Sum).Sum

$OverallOutput = ($Records |
    Measure-Object -Property OutputTokens -Sum).Sum

$OverallCacheCreation = ($Records |
    Measure-Object -Property CacheCreationTokens -Sum).Sum

$OverallCacheRead = ($Records |
    Measure-Object -Property CacheReadTokens -Sum).Sum

$OverallTotal = ($Records |
    Measure-Object -Property TotalTokens -Sum).Sum

if ($null -eq $OverallInput) {
    $OverallInput = 0
}

if ($null -eq $OverallOutput) {
    $OverallOutput = 0
}

if ($null -eq $OverallCacheCreation) {
    $OverallCacheCreation = 0
}

if ($null -eq $OverallCacheRead) {
    $OverallCacheRead = 0
}

if ($null -eq $OverallTotal) {
    $OverallTotal = 0
}

# ============================================================
# PROJECT GROUPS
# ============================================================

$ProjectGroups = $Records |
    Group-Object -Property Project |
    Sort-Object {
        ($_.Group |
            Measure-Object -Property TotalTokens -Sum).Sum
    } -Descending

# ============================================================
# CREATE ALL-PROJECTS CSV
#
# This contains EVERY detailed usage record from ALL projects.
# ============================================================

$AllCsvRows = @(
    $Records |
        Sort-Object Project, Timestamp |
        ForEach-Object {

            [PSCustomObject]@{
                Timestamp            = Format-DateTimeLocal $_.Timestamp
                Project              = $_.Project
                SessionId            = $_.SessionId
                InputTokens          = $_.InputTokens
                OutputTokens         = $_.OutputTokens
                CacheCreationTokens  = $_.CacheCreationTokens
                CacheReadTokens      = $_.CacheReadTokens
                TotalTokens          = $_.TotalTokens
            }
        }
)

if ($AllCsvRows.Count -gt 0) {

    $AllCsvRows |
        Export-Csv `
            -LiteralPath $AllProjectsCsv `
            -NoTypeInformation `
            -Encoding UTF8
}

# ============================================================
# CREATE ONE DETAILED CSV PER PROJECT
#
# Each project CSV contains EVERY detailed usage record
# belonging to that project.
# ============================================================

$ProjectCsvFiles = New-Object System.Collections.Generic.List[object]

foreach ($ProjectGroup in $ProjectGroups) {

    $ProjectName = $ProjectGroup.Name

    $SafeProjectName = Get-SafeFileName $ProjectName

    $ProjectCsvFileName = "project-${SafeProjectName}.csv"

    $ProjectCsvPath = Join-Path `
        $WeekDirectory `
        $ProjectCsvFileName

    $ProjectCsvRows = @(
        $ProjectGroup.Group |
            Sort-Object Timestamp |
            ForEach-Object {

                [PSCustomObject]@{
                    Timestamp            = Format-DateTimeLocal $_.Timestamp
                    Project              = $_.Project
                    SessionId            = $_.SessionId
                    InputTokens          = $_.InputTokens
                    OutputTokens         = $_.OutputTokens
                    CacheCreationTokens  = $_.CacheCreationTokens
                    CacheReadTokens      = $_.CacheReadTokens
                    TotalTokens          = $_.TotalTokens
                }
            }
    )

    if ($ProjectCsvRows.Count -gt 0) {

        $ProjectCsvRows |
            Export-Csv `
                -LiteralPath $ProjectCsvPath `
                -NoTypeInformation `
                -Encoding UTF8
    }

    $ProjectTotal = (
        $ProjectGroup.Group |
        Measure-Object -Property TotalTokens -Sum
    ).Sum

    $ProjectInput = (
        $ProjectGroup.Group |
        Measure-Object -Property InputTokens -Sum
    ).Sum

    $ProjectOutput = (
        $ProjectGroup.Group |
        Measure-Object -Property OutputTokens -Sum
    ).Sum

    $ProjectCacheCreation = (
        $ProjectGroup.Group |
        Measure-Object -Property CacheCreationTokens -Sum
    ).Sum

    $ProjectCacheRead = (
        $ProjectGroup.Group |
        Measure-Object -Property CacheReadTokens -Sum
    ).Sum

    $SessionCount = @(
        $ProjectGroup.Group |
        Select-Object -ExpandProperty SessionId -Unique
    ).Count

    if ($null -eq $ProjectTotal) {
        $ProjectTotal = 0
    }

    if ($null -eq $ProjectInput) {
        $ProjectInput = 0
    }

    if ($null -eq $ProjectOutput) {
        $ProjectOutput = 0
    }

    if ($null -eq $ProjectCacheCreation) {
        $ProjectCacheCreation = 0
    }

    if ($null -eq $ProjectCacheRead) {
        $ProjectCacheRead = 0
    }

    $ProjectUsageRatio = 0

    if ($OverallTotal -gt 0) {
        $ProjectUsageRatio =
            [double]$ProjectTotal / [double]$OverallTotal
    }

    $ProjectCsvFiles.Add([PSCustomObject]@{
        Project        = $ProjectName
        File           = $ProjectCsvFileName
        Sessions       = $SessionCount
        Records        = $ProjectGroup.Count
        Input          = $ProjectInput
        Output         = $ProjectOutput
        CacheCreation  = $ProjectCacheCreation
        CacheRead      = $ProjectCacheRead
        Total          = $ProjectTotal
        UsageRatio     = $ProjectUsageRatio
    })
}

# ============================================================
# BUILD SUMMARY MARKDOWN
# ============================================================

$Report = New-Object System.Collections.Generic.List[string]

$Report.Add("# Claude Code Weekly Usage Report")
$Report.Add("")

$Report.Add(
    "**Reporting period:** $(Format-DateTimeLocal $CurrentReset) -> $(Format-DateTimeLocal $NextReset)"
)

$Report.Add("")

$Report.Add("**Weekly window source:** $WindowSource")

$Report.Add("")

$Report.Add("**Generated:** $(Format-DateTimeLocal (Get-Date))")

$Report.Add("")

$Report.Add("---")
$Report.Add("")

# ============================================================
# OVERALL USAGE
# ============================================================

$Report.Add("## Overall Usage")
$Report.Add("")

$Report.Add("| Metric | Tokens |")
$Report.Add("|---|---:|")
$Report.Add("| Input tokens | $(Format-Number $OverallInput) |")
$Report.Add("| Output tokens | $(Format-Number $OverallOutput) |")
$Report.Add("| Cache creation input tokens | $(Format-Number $OverallCacheCreation) |")
$Report.Add("| Cache read input tokens | $(Format-Number $OverallCacheRead) |")
$Report.Add("| **Total token activity** | **$(Format-Number $OverallTotal)** |")

$Report.Add("")

# ============================================================
# PROJECT SUMMARY
#
# Projects are columns and metrics are rows.
# Usage % = project's total token activity / overall total.
# ============================================================

$Report.Add("## Usage by Project / Workspace")
$Report.Add("")

if ($ProjectCsvFiles.Count -eq 0) {

    $Report.Add("No usage records were found for this reporting period.")
    $Report.Add("")

}
else {

    # Header
    $Header = "| Metric |"

    foreach ($Project in $ProjectCsvFiles) {
        $Header += " $($Project.Project) |"
    }

    $Report.Add($Header)

    # Separator
    $Separator = "|---|"

    foreach ($Project in $ProjectCsvFiles) {
        $Separator += "---:|"
    }

    $Report.Add($Separator)

    # Sessions
    $Row = "| Sessions |"

    foreach ($Project in $ProjectCsvFiles) {
        $Row += " $($Project.Sessions) |"
    }

    $Report.Add($Row)

    # Records
    $Row = "| Records |"

    foreach ($Project in $ProjectCsvFiles) {
        $Row += " $($Project.Records) |"
    }

    $Report.Add($Row)

    # Input
    $Row = "| Input |"

    foreach ($Project in $ProjectCsvFiles) {
        $Row += " $(Format-Number $Project.Input) |"
    }

    $Report.Add($Row)

    # Output
    $Row = "| Output |"

    foreach ($Project in $ProjectCsvFiles) {
        $Row += " $(Format-Number $Project.Output) |"
    }

    $Report.Add($Row)

    # Cache Creation
    $Row = "| Cache Create |"

    foreach ($Project in $ProjectCsvFiles) {
        $Row += " $(Format-Number $Project.CacheCreation) |"
    }

    $Report.Add($Row)

    # Cache Read
    $Row = "| Cache Read |"

    foreach ($Project in $ProjectCsvFiles) {
        $Row += " $(Format-Number $Project.CacheRead) |"
    }

    $Report.Add($Row)

    # Total
    $Row = "| **Total** |"

    foreach ($Project in $ProjectCsvFiles) {
        $Row += " **$(Format-Number $Project.Total)** |"
    }

    $Report.Add($Row)

    # Usage %
    $Row = "| **Usage %** |"

    foreach ($Project in $ProjectCsvFiles) {
        $Row += " **$(Format-Percent $Project.UsageRatio)** |"
    }

    $Report.Add($Row)

    $Report.Add("")
}

$Report.Add("---")
$Report.Add("")

# ============================================================
# FILES
# ============================================================

$Report.Add("## Generated Files")
$Report.Add("")

$Report.Add("| Type | File | Description |")
$Report.Add("|---|---|---|")

$Report.Add(
    "| Comprehensive CSV | ``all-projects.csv`` | Detailed usage records for all projects |"
)

foreach ($Project in $ProjectCsvFiles) {

    $Report.Add(
        "| Project CSV | ``$($Project.File)`` | Detailed usage records for $($Project.Project) |"
    )
}

$Report.Add("")

$Report.Add("---")
$Report.Add("")

# ============================================================
# TECHNICAL INFORMATION
# ============================================================

$Report.Add("## Technical Information")
$Report.Add("")

$Report.Add("- Claude Code JSONL directory: ``$ClaudeProjects``")
$Report.Add("- Weekly report directory: ``$WeekDirectory``")
$Report.Add("- JSONL files scanned: $FilesScanned")
$Report.Add("- JSONL lines scanned: $(Format-Number $LinesScanned)")
$Report.Add("- JSONL lines inside reporting period: $(Format-Number $LinesInPeriod)")
$Report.Add("- Lines carrying token usage: $(Format-Number $UsageLinesInPeriod)")
$Report.Add("- Repeated lines merged into an existing response: $(Format-Number $DuplicateUsageLines)")
$Report.Add("- Usage records (distinct API responses): $(Format-Number $Records.Count)")
$Report.Add("- Projects / workspaces found: $($ProjectGroups.Count)")
$Report.Add("- Sessions found: $((@($Records | Select-Object -ExpandProperty SessionId -Unique)).Count)")
$Report.Add("- Project CSV files generated: $($ProjectCsvFiles.Count)")
$Report.Add("- Comprehensive CSV: ``all-projects.csv``")

$Report.Add("")

$Report.Add("### Detailed CSV fields")
$Report.Add("")

$Report.Add("- ``Timestamp``")
$Report.Add("- ``Project``")
$Report.Add("- ``SessionId``")
$Report.Add("- ``InputTokens``")
$Report.Add("- ``OutputTokens``")
$Report.Add("- ``CacheCreationTokens``")
$Report.Add("- ``CacheReadTokens``")
$Report.Add("- ``TotalTokens``")

$Report.Add("")

$Report.Add("### Important note")
$Report.Add("")

$Report.Add(
    "The CSV files contain the detailed usage records found in Claude Code JSONL files during the reporting period."
)

$Report.Add("")

$Report.Add(
    "The total shown in this report is the sum of the token fields recorded in Claude Code JSONL usage records."
)

$Report.Add("")

$Report.Add(
    "This should be treated as token activity reported by Claude Code, not as an exact percentage of the Claude subscription weekly allowance."
)

$Report.Add("")

$Report.Add(
    "Project / Workspace is used as the practical grouping for different VS Code workspaces. Claude Code logs do not directly label a VS Code window instance."
)

$Report.Add("")

$Report.Add(
    "Usage % represents each project's share of the total token activity recorded during the reporting period."
)

$Report.Add("")

$Report.Add(
    "Usage records stored under a subagents directory are attributed to their parent project and parent session."
)

$Report.Add("")

$Report.Add(
    "Claude Code logs one line per content block of a response and repeats the response's usage on each line. Lines with the same message id are merged into one record, keeping the largest value of each token field, so every API response is counted once."
)

$Report.Add("")

# ============================================================
# WRITE SUMMARY FILE
# ============================================================

$ReportText = $Report -join [Environment]::NewLine

[System.IO.File]::WriteAllText(
    $SummaryFile,
    $ReportText,
    [System.Text.UTF8Encoding]::new($false)
)

# ============================================================
# CONSOLE OUTPUT
# ============================================================

Write-Host ""
Write-Host "Claude Code Weekly Usage Report" -ForegroundColor Cyan
Write-Host "================================" -ForegroundColor Cyan
Write-Host ""

Write-Host "Reporting period:"
Write-Host "  $(Format-DateTimeLocal $CurrentReset)"
Write-Host "  ->"
Write-Host "  $(Format-DateTimeLocal $NextReset)"
Write-Host ""

Write-Host "Total token activity:"
Write-Host "  $(Format-Number $OverallTotal)" -ForegroundColor Green
Write-Host ""

Write-Host "Projects / workspaces:"
Write-Host "  $($ProjectGroups.Count)"
Write-Host ""

Write-Host "Usage records (distinct API responses):"
Write-Host "  $($Records.Count)"
Write-Host ""

Write-Host "Project CSV files:"
Write-Host "  $($ProjectCsvFiles.Count)"
Write-Host ""

Write-Host "Comprehensive CSV:"
Write-Host "  all-projects.csv"
Write-Host ""

Write-Host "Weekly report folder:"
Write-Host "  $WeekDirectory" -ForegroundColor Yellow
Write-Host ""

Write-Host "Summary:"
Write-Host "  $SummaryFile" -ForegroundColor Yellow
Write-Host ""

Write-Host "Done." -ForegroundColor Green
Write-Host ""