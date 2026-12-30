[CmdletBinding()]
param(
    [string]$Ref = 'main',
    [switch]$Wait,
    [string]$RunId,
    [switch]$SignedCandidate,
    [switch]$Fresh
)

# The checks below read a missing detail as empty and reject it. A caller's strict mode would throw instead.
Set-StrictMode -Off
$ErrorActionPreference = 'Stop'
$repository = 'xntsO/Vendroid'
$workflow = 'build-test-debug.yml'
$gate = 'Validate collected evidence'
$signingJobs = 'Signed Vendroid APK', 'Encrypt existing signing key for Google Play'
# What a complete ordinary run keeps. Update this with the workflow's upload steps.
$requiredArtifacts = @('android-verification-reports', 'vendroid-third-party-source')
foreach ($channel in 'stable', 'preview', 'gpt-candidate') {
    $requiredArtifacts += "qemu-diagnostics-$channel-uhci", "qemu-diagnostics-$channel-xhci",
        "vendroid-e2e-$channel-apk", "android-apk-verification-reports-$channel"
}

function Invoke-GitHub {
    param([string[]]$Arguments)
    $output = & gh @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "GitHub CLI failed: gh $($Arguments -join ' ')"
    }
    return $output
}

function Get-Api {
    param([string]$Path)
    Invoke-GitHub @('api', "repos/$repository/$Path") | ConvertFrom-Json
}

function Get-BranchSha {
    (Get-Api "git/ref/heads/$([Uri]::EscapeDataString($Ref))").object.sha
}

function Test-OrdinaryRun {
    param($Run)
    $Run.display_title -cmatch '^Build and test\s\S+$'
}

# A queued run can lack a start time, so a first attempt then uses its creation time. A rerun keeps its old
# creation time. Without a usable time a run counts as the newest, so an older pass cannot hide it.
function Get-StartTime {
    param($Run)
    if ($Run.run_started_at) { return [DateTimeOffset]$Run.run_started_at }
    if ($Run.run_attempt -eq 1 -and $Run.created_at) { return [DateTimeOffset]$Run.created_at }
    [DateTimeOffset]::MaxValue
}

# The newest run for this branch and commit decides, so an older pass never hides a later failure.
# PR runs test a merge commit instead. Signed and key-export runs are never reused, but a failed one counts.
function Find-Run {
    param([string]$Sha)
    $branch = [Uri]::EscapeDataString($Ref)
    $runs = (Get-Api "actions/workflows/$workflow/runs?branch=$branch&head_sha=$Sha&per_page=100").workflow_runs |
        Where-Object { $_.event -in 'push', 'workflow_dispatch' -and $_.head_branch -ceq $Ref -and $_.head_sha -ceq $Sha } |
        Sort-Object { Get-StartTime $_ }, run_number -Descending
    foreach ($candidate in $runs) {
        $failed = $candidate.status -eq 'completed' -and $candidate.conclusion -ne 'success'
        if ($failed -or (Test-OrdinaryRun $candidate)) { return $candidate }
    }
}

# Returns why a run cannot replace a new one, or nothing when it can. Missing details count against it.
# A run that passes every check also gets a summary of what was checked.
function Get-RunProblem {
    param($Run, [switch]$AllowUnfinished)
    if ($Run.status -eq 'completed' -and $Run.conclusion -ne 'success') { return "it ended as '$($Run.conclusion)'" }
    if (-not (Test-OrdinaryRun $Run)) { return 'it was not an ordinary validation run' }
    if ($Run.run_attempt -ne 1) { return 'it was rerun and may mix evidence from different attempts' }
    if ($Run.status -ne 'completed') {
        if ($AllowUnfinished) { return }
        return 'it has not finished'
    }
    $jobs = (Get-Api "actions/runs/$($Run.id)/attempts/1/jobs?per_page=100").jobs
    foreach ($name in $signingJobs) {
        $conclusion = ($jobs | Where-Object { $_.name -ceq $name }).conclusion
        if ("$conclusion" -cne 'skipped') { return "'$name' is not listed as skipped" }
    }
    $passed = @($jobs | Where-Object { $_.name -ceq $gate -and $_.conclusion -eq 'success' })
    if ($passed.Count -ne 1) { return "'$gate' did not pass" }
    $available = @((Get-Api "actions/runs/$($Run.id)/artifacts?per_page=100").artifacts |
        Where-Object { $_.expired -eq $false } | ForEach-Object { $_.name })
    $missing = $requiredArtifacts | Where-Object { $_ -cnotin $available }
    if ($missing) { return "its evidence is missing or expired: $($missing -join ', ')" }
    $elapsed = try {
        '{0:h\:mm\:ss}' -f ([DateTimeOffset]$passed[0].completed_at - [DateTimeOffset]$Run.run_started_at)
    } catch { 'an unknown time' }
    $Run | Add-Member -NotePropertyName summary -NotePropertyValue ("Run $($Run.id) passed '$gate' for $($Run.head_sha) " +
        "in $elapsed. $($available.Count) artifacts are available, including all $($requiredArtifacts.Count) required.")
}

Get-Command gh -ErrorAction Stop | Out-Null
$sha = $null
$found = $null
$followed = $false
if ($RunId) {
    if ($RunId -notmatch '^\d+$') { throw 'RunId must be a numeric GitHub Actions run ID.' }
    if ($SignedCandidate -or $Fresh) { throw 'SignedCandidate and Fresh apply to a new dispatch. Follow an existing run with -RunId and -Wait.' }
} elseif (-not $Fresh -and -not $SignedCandidate) {
    try {
        $sha = Get-BranchSha
    } catch {
        throw "Cannot read branch '$Ref' in $repository. Push it first, or check 'gh auth status'. $_"
    }
    $found = Find-Run $sha
    # The run of a push that just landed takes a few seconds to appear, and a dispatch would repeat its work.
    for ($try = 0; -not $found -and $try -lt 3 -and $Ref -cmatch '^(main|release/[^/]+)$'; $try++) {
        Start-Sleep -Seconds 5
        $found = Find-Run $sha
    }
    if ($found) {
        $problem = Get-RunProblem $found -AllowUnfinished
        if ($problem) {
            Write-Host "Not reusing run $($found.id): $problem."
        } else {
            $RunId = [string]$found.id
            $followed = $found.status -ne 'completed'
            $action = if ($followed) { 'Following unfinished' } else { 'Reusing passed' }
            Write-Host "$action run $RunId for $Ref at $sha. Use -Fresh to force a new run."
        }
    }
}

if (-not $RunId) {
    $validationId = [Guid]::NewGuid().ToString('N')
    $dispatchArguments = @('workflow', 'run', $workflow, '--repo', $repository,
        '--ref', $Ref, '-f', "validation_id=$validationId")
    if ($SignedCandidate) { $dispatchArguments += @('-f', 'signed_candidate=true') }
    Invoke-GitHub $dispatchArguments | Out-Null
    $deadline = [DateTime]::UtcNow.AddSeconds(60)
    do {
        $runs = Invoke-GitHub @('run', 'list', '--repo', $repository,
            '--workflow', $workflow, '--event', 'workflow_dispatch',
            '--branch', $Ref, '--limit', '30', '--json', 'databaseId,displayTitle,headSha') | ConvertFrom-Json
        # Signed runs use another title prefix, but every title ends with the unique ID.
        $match = $runs | Where-Object { $_.displayTitle -cmatch "\s$validationId$" } | Select-Object -First 1
        if ($match) { $RunId = [string]$match.databaseId; break }
        Start-Sleep -Seconds 3
    } while ([DateTime]::UtcNow -lt $deadline)
    if (-not $RunId) {
        throw "Dispatch accepted, but run lookup timed out. Find the run ending in '$validationId' in GitHub Actions."
    }
    Write-Host "Started run $RunId for $Ref at $($match.headSha)."
    if ($sha -and $match.headSha -cne $sha) {
        Write-Warning "$Ref moved from $sha during dispatch. This run tests the newer commit."
    }
    $sha = $match.headSha
}

Write-Host "Validation runs on GitHub Actions. No local build or USB write is performed."
Write-Host "https://github.com/$repository/actions/runs/$RunId"
Write-Host "Download evidence when the run finishes: gh run download $RunId --repo $repository --dir validation-$RunId"
if ($Wait -and -not $found.summary) {
    for ($retries = 3; ; $retries--) {
        & gh run watch $RunId --repo $repository --interval 10 --exit-status
        $watchExit = $LASTEXITCODE
        if ($watchExit -eq 0) { break }
        # gh can stop watching early. Resume only while GitHub confirms that the run is unfinished.
        $status = try { (Get-Api "actions/runs/$RunId").status } catch { $null }
        if ($retries -eq 0 -or -not $status -or $status -eq 'completed') { exit $watchExit }
        Write-Host "gh stopped watching run $RunId while it was '$status'. Watching it again."
        Start-Sleep -Seconds 10
    }
    if ($followed) {
        # Another run may have tested this commit during the wait. The newest one still decides.
        $found = Get-Api "actions/runs/$RunId"
        $newest = Find-Run $sha
        if ($newest -and [string]$newest.id -ne $RunId) {
            $found = $newest
            $RunId = [string]$newest.id
            Write-Host "A newer run of this commit now decides: https://github.com/$repository/actions/runs/$RunId"
        }
        $problem = Get-RunProblem $found
        if ($problem) { throw "Run $RunId cannot be used as validation: $problem. Run this command again." }
    }
    if ($sha) {
        $head = try { Get-BranchSha } catch { $null }  # Only a notice, so a failed lookup must not fail the run.
        if ($head -and $head -cne $sha) { Write-Warning "$Ref is now at $head. This result covers only $sha." }
    }
}
# A completed lookup already has its evidence. For a branch request that
# returns immediately, fetch job progress without loading logs or annotations.
# Keep the full view for an explicit run ID and after watching a new run.
if ($found.summary) {
    $found.summary
} elseif (-not $Wait -and $sha) {
    $progress = Get-Api "actions/runs/$RunId/jobs?per_page=100"
    Write-Host "Job snapshot for run $RunId. Use -RunId $RunId -Wait for the final result."
    if (-not $progress.jobs) { Write-Host 'GitHub has not listed any jobs yet.' }
    foreach ($job in $progress.jobs) {
        $state = if ($job.conclusion) { $job.conclusion } else { $job.status }
        "  [$state] $($job.name)"
    }
} else {
    Invoke-GitHub @('run', 'view', $RunId, '--repo', $repository)
}
