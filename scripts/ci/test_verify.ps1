# Runs verify.ps1 against a fake gh, so nothing reaches GitHub.
# CI: pwsh -NoProfile -File scripts/ci/test_verify.ps1
$ErrorActionPreference = 'Stop'
$verify = Join-Path $PSScriptRoot '../verify.ps1'
$tested = 'a' * 40
$gateJob = 'Validate collected evidence'
# Spelled out here so that a name dropped from verify.ps1 fails a case.
$evidence = 'qemu-diagnostics-stable-uhci', 'qemu-diagnostics-stable-xhci',
    'qemu-diagnostics-preview-uhci', 'qemu-diagnostics-preview-xhci',
    'qemu-diagnostics-gpt-candidate-uhci', 'qemu-diagnostics-gpt-candidate-xhci',
    'android-verification-reports', 'android-apk-verification-reports-stable',
    'android-apk-verification-reports-preview', 'android-apk-verification-reports-gpt-candidate',
    'vendroid-e2e-stable-apk', 'vendroid-e2e-preview-apk', 'vendroid-e2e-gpt-candidate-apk',
    'vendroid-third-party-source'

function New-Run {
    param([hashtable]$With = @{})
    $value = @{
        id = 100; event = 'push'; head_branch = 'main'; head_sha = $tested; run_attempt = 1; run_number = 1
        status = 'completed'; conclusion = 'success'
        created_at = '2026-12-29T10:00:00Z'; run_started_at = '2026-12-29T10:00:00Z'
        display_title = "Build and test $tested"
    }
    foreach ($key in $With.Keys) { $value[$key] = $With[$key] }
    $value
}

function New-Job {
    param($Name, $Conclusion = 'success')
    @{ name = $Name; conclusion = $Conclusion; completed_at = '2026-12-29T10:28:47Z' }
}

function New-Artifact { param($Name, $Expired = $false) @{ name = $Name; expired = $Expired } }

# The fakes share $mock by reference. verify.ps1 calls them from its own scopes.
function Start-Sleep { $mock.sleeps++ }

function gh {
    $call = $args -join ' '
    $mock.calls += $call
    $global:LASTEXITCODE = 0
    if ($mock.fail -and $call -like $mock.fail) { $global:LASTEXITCODE = 1; return }
    switch -Wildcard ($call) {
        'api repos/xntsO/Vendroid/git/ref/heads/*' {
            $mock.headReads++
            $head = if ($mock.laterHead -and $mock.headReads -gt 1) { $mock.laterHead } else { $mock.head }
            return ConvertTo-Json @{ object = @{ sha = $head } }
        }
        'api *workflows/build-test-debug.yml/runs[?]*' {
            $mock.lookups++
            $listed = if ($mock.laterRuns -and $mock.lookups -gt 1) { $mock.laterRuns } else { $mock.runs }
            $visible = @(if ($mock.lookups -gt $mock.hiddenLookups) { $listed })
            return ConvertTo-Json @{ workflow_runs = $visible } -Depth 5
        }
        'api */attempts/1/jobs[?]*' { return ConvertTo-Json @{ jobs = @($mock.jobs) } -Depth 5 }
        'api */actions/runs/*/jobs[?]*' { return ConvertTo-Json @{ jobs = @($mock.progress) } -Depth 5 }
        'api */artifacts[?]*' { return ConvertTo-Json @{ artifacts = @($mock.artifacts) } -Depth 5 }
        'api */actions/runs/*' {
            $mock.statusReads++
            $current = if ($mock.statusReads -le $mock.unfinishedReads) { New-Run $running } else { $mock.final }
            return ConvertTo-Json $current
        }
        'workflow run *' {
            if ($call -match 'validation_id=([0-9a-f]{32})') { $mock.id = $Matches[1] }
            return
        }
        'run list *' {
            $listed = @{ databaseId = 900; displayTitle = "$($mock.prefix) $($mock.id)"; headSha = $mock.dispatchedHead }
            return ConvertTo-Json @($listed)
        }
        'run watch *' {
            $global:LASTEXITCODE = $mock.watchExits[[Math]::Min($mock.watches, $mock.watchExits.Count - 1)]
            $mock.watches++
            return
        }
        'run view *' { return 'run summary' }
        default { throw "Unexpected gh call: $call" }
    }
}

function Invoke-Verify {
    param([hashtable]$Parameters = @{}, [hashtable]$State = @{})
    $mock = @{
        calls = @(); sleeps = 0; lookups = 0; hiddenLookups = 0; fail = $null; id = $null
        watches = 0; watchExits = @(0); statusReads = 0; unfinishedReads = 0
        head = $tested; headReads = 0; laterHead = $null; laterRuns = $null
        dispatchedHead = $tested; prefix = 'Build and test'
        runs = @(New-Run); final = New-Run
        progress = @(@{ name = 'USB tests'; status = 'in_progress'; conclusion = $null })
        jobs = @(New-Job $gateJob) + $unsignedJobs
        artifacts = @($evidence | ForEach-Object { New-Artifact $_ })
    }
    foreach ($key in $State.Keys) { $mock[$key] = $State[$key] }
    $failure = $null
    # A terminating error prevents assignment of a pipeline's earlier output.
    $lines = [System.Collections.Generic.List[string]]::new()
    $global:LASTEXITCODE = 0
    Set-StrictMode -Version Latest  # A caller's strict mode must not change any result.
    try { & $verify @Parameters *>&1 | ForEach-Object { $lines.Add([string]$_) } } catch { $failure = "$_" }
    @{
        output = $lines -join "`n"; error = $failure; exit = $LASTEXITCODE; sleeps = $mock.sleeps; watches = $mock.watches
        calls = $mock.calls -join "`n"; dispatches = @($mock.calls -like 'workflow run *').Count
    }
}

$script:failures = 0
$script:checks = 0
function Assert-Case {
    param([string]$Name, [bool]$Passed, $Result)
    $script:checks++
    if ($Passed) { return }
    $script:failures++
    Write-Host "FAIL: $Name`n  error: $($Result.error)`n  exit: $($Result.exit)`n  output: $($Result.output)`n  calls: $($Result.calls)"
}

$apkJob = 'Signed Vendroid APK'
$exportJob = 'Encrypt existing signing key for Google Play'
$unsignedJobs = @((New-Job $apkJob 'skipped'), (New-Job $exportJob 'skipped'))
$dispatch = @{ event = 'workflow_dispatch'; display_title = 'Build and test 0123abc' }
$later = @{ id = 200; run_number = 2; run_started_at = '2026-12-29T11:00:00Z' }
$running = @{ status = 'in_progress'; conclusion = $null }
$queued = @{ status = 'queued'; conclusion = $null; run_started_at = $null }
$signed = @{ event = 'workflow_dispatch'; display_title = 'Signed candidate 0123abc' }

# Reused without a dispatch.
$cases = [ordered]@{
    'a passed push' = @{}
    'a folded run name' = @{ runs = @(New-Run @{ display_title = "Build and test`n0123abc" }) }
    'a passed unsigned dispatch' = @{ runs = @(New-Run $dispatch) }
    'an ordinary pass older than a signed pass' = @{ runs = @((New-Run ($signed + $later)), (New-Run)) }
    'a pass newer than a failure' = @{ runs = @((New-Run), (New-Run @{ id = 50; conclusion = 'failure'; run_started_at = '2026-12-29T09:00:00Z' })) }
}
foreach ($name in $cases.Keys) {
    $result = Invoke-Verify -Parameters @{ Wait = $true } -State $cases[$name]
    Assert-Case "reuses $name" ($result.dispatches -eq 0 -and -not $result.error -and
        $result.output -match "Reusing passed run 100 for main at $tested" -and
        $result.output -match "Run 100 passed '$gateJob' for $tested in 0:28:47. 14 artifacts are available, including all 14 " -and
        @($result.calls -split "`n").Count -eq 4 -and $result.calls -cnotmatch '(?m)^run ') $result
}

# Not usable, so exactly one new ordinary run starts.
$cases = [ordered]@{
    'no run' = @{ runs = @() }
    'a PR run of the same head' = @{ runs = @(New-Run @{ event = 'pull_request' }) }
    'another branch' = @{ runs = @(New-Run @{ head_branch = 'other' }) }
    'another commit' = @{ runs = @(New-Run @{ head_sha = 'c' * 40 }) }
    'a failure after a pass' = @{ runs = @((New-Run), (New-Run ($later + @{ conclusion = 'failure' }))) }
    'a cancellation after a pass' = @{ runs = @((New-Run), (New-Run ($later + @{ conclusion = 'cancelled' }))) }
    'an old run whose rerun failed after a pass' = @{ runs = @((New-Run @{ run_number = 2 }),
        (New-Run @{ id = 50; run_attempt = 2; conclusion = 'failure'; run_started_at = '2026-12-29T12:00:00Z' })) }
    'a signed failure after a pass' = @{ runs = @((New-Run), (New-Run ($signed + $later + @{ conclusion = 'failure' }))) }
    'a failure that started in the same second as a pass' = @{ runs = @((New-Run),
        (New-Run @{ id = 200; run_number = 2; conclusion = 'failure' })) }
    'an old run whose rerun is queued without a start time' = @{ runs = @((New-Run @{ run_number = 2 }),
        (New-Run ($queued + @{ id = 50; run_attempt = 2; created_at = '2026-12-29T09:00:00Z' }))) }
    'only a signed pass' = @{ runs = @(New-Run $signed) }
    'only a running signed build' = @{ runs = @(New-Run ($signed + $running)) }
    'a passed rerun' = @{ runs = @(New-Run @{ run_attempt = 2 }) }
    'a running rerun' = @{ runs = @(New-Run ($running + @{ run_attempt = 2 })) }
    'a missing gate' = @{ jobs = $unsignedJobs }
    'a skipped gate' = @{ jobs = @(New-Job $gateJob 'skipped') + $unsignedJobs }
    'an executed signing job' = @{ jobs = @((New-Job $gateJob), (New-Job $apkJob), (New-Job $exportJob 'skipped')) }
    'a key export' = @{ jobs = @((New-Job $gateJob), (New-Job $apkJob 'skipped'), (New-Job $exportJob)) }
    'an unlisted signing job' = @{ jobs = @((New-Job $gateJob), (New-Job $exportJob 'skipped')) }
    'a signing job without a conclusion' = @{ jobs = @((New-Job $gateJob), (New-Job $apkJob $null), (New-Job $exportJob 'skipped')) }
    'no artifacts' = @{ artifacts = @() }
    'an artifact without an expiry state' = @{ artifacts = @($evidence | ForEach-Object { @{ name = $_ } }) }
}
foreach ($item in $evidence) {
    $others = @($evidence -ne $item | ForEach-Object { New-Artifact $_ })
    $cases["missing $item"] = @{ artifacts = $others }
    $cases["expired $item"] = @{ artifacts = $others + (New-Artifact $item $true) }
}
foreach ($name in $cases.Keys) {
    $result = Invoke-Verify -State $cases[$name]
    Assert-Case "starts a new run for $name" ($result.dispatches -eq 1 -and -not $result.error -and
        $result.output -match "Started run 900 for main at $tested" -and $result.output -cnotmatch '(Reusing|Following)' -and
        $result.calls -notmatch 'signed_candidate|run view' -and
        $result.calls -match 'actions/runs/900/jobs\?per_page=100') $result
}

# Work in progress is followed, then checked again when it finishes.
$state = @{ runs = @((New-Run @{ id = 50; run_started_at = '2026-12-29T09:00:00Z' }), (New-Run ($running + $dispatch))) }
$result = Invoke-Verify -Parameters @{ Wait = $true } -State $state
Assert-Case 'follows a running match' ($result.dispatches -eq 0 -and -not $result.error -and
    $result.output -match 'Following unfinished run 100 ' -and
    $result.calls -match 'run watch 100 --repo xntsO/Vendroid --interval 10 --exit-status' -and
    $result.output -match "Run 100 passed '$gateJob'" -and $result.calls -notmatch 'run view') $result
$result = Invoke-Verify -State $state
Assert-Case 'shows job progress with one extra request' ($result.watches -eq 0 -and -not $result.error -and
    @($result.calls -split "`n").Count -eq 3 -and $result.calls -match 'actions/runs/100/jobs\?per_page=100' -and
    $result.output -match '\[in_progress\] USB tests' -and $result.output -notmatch 'passed') $result
$result = Invoke-Verify -State ($state + @{ progress = @((New-Job 'Android' 'failure'), (New-Job 'Signing' 'skipped')) })
Assert-Case 'shows finished job conclusions without claiming a result' ($result.dispatches -eq 0 -and
    $result.output -match '\[failure\] Android' -and $result.output -match '\[skipped\] Signing' -and
    $result.output -notmatch 'passed') $result
$result = Invoke-Verify -State ($state + @{ progress = @() })
Assert-Case 'does not dispatch if jobs have not appeared' ($result.dispatches -eq 0 -and
    $result.output -match 'not listed any jobs' -and $result.output -match '-RunId 100 -Wait') $result
$result = Invoke-Verify -State ($state + @{ fail = 'api */actions/runs/100/jobs[?]*' })
Assert-Case 'progress failure cannot start another build' ($result.dispatches -eq 0 -and
    $result.error -match 'GitHub CLI failed' -and $result.output -match 'Following unfinished run 100') $result
foreach ($name in 'a null', 'an empty', 'no') {
    $new = New-Run ($queued + @{ id = 200; run_number = 2; created_at = '2026-12-29T11:00:00Z' })
    if ($name -eq 'an empty') { $new.run_started_at = '' }
    if ($name -eq 'no') { $new.Remove('run_started_at') }
    $result = Invoke-Verify -State @{ runs = @((New-Run), $new) }
    Assert-Case "follows a newer queued run with $name start time" ($result.dispatches -eq 0 -and -not $result.error -and
        $result.output -match 'Following unfinished run 200 ' -and $result.output -notmatch 'Reusing') $result
}
$result = Invoke-Verify -Parameters @{ Wait = $true } -State ($state + @{ laterHead = 'b' * 40 })
Assert-Case 'reports a branch that moved during the wait' (-not $result.error -and
    $result.output -match "main is now at b{40}. This result covers only $tested") $result
$result = Invoke-Verify -Parameters @{ Wait = $true } -State ($state + @{ artifacts = @() })
Assert-Case 'rejects a followed run without evidence' ($result.dispatches -eq 0 -and
    $result.error -match 'Run 100 cannot be used as validation: its evidence is missing') $result
$result = Invoke-Verify -Parameters @{ Wait = $true } -State ($state + @{ final = New-Run @{ run_attempt = 2 } })
Assert-Case 'rejects a followed run that was rerun' ($result.error -match 'it was rerun') $result
$outcomes = [ordered]@{ failure = "it ended as 'failure'"; cancelled = "it ended as 'cancelled'"; unfinished = 'it has not finished' }
foreach ($name in $outcomes.Keys) {
    $change = if ($name -eq 'unfinished') { $running } else { @{ conclusion = $name } }
    $result = Invoke-Verify -Parameters @{ Wait = $true } -State ($state + @{ laterRuns = @((New-Run), (New-Run ($later + $change))) })
    Assert-Case "rejects a followed pass with a newer $name run" (
        $result.error -match "Run 200 cannot be used as validation: $($outcomes[$name])") $result
}
$result = Invoke-Verify -Parameters @{ Wait = $true } -State ($state + @{ laterRuns = @((New-Run), (New-Run $later)) })
Assert-Case 'accepts a newer pass after following' (-not $result.error -and
    $result.output -match "Run 200 passed '$gateJob'") $result

# A watch that stops early resumes only while the run is known to be unfinished.
$result = Invoke-Verify -Parameters @{ Wait = $true } -State ($state + @{ watchExits = 1, 0; unfinishedReads = 1 })
Assert-Case 'resumes a watch that stopped early' ($result.watches -eq 2 -and $result.exit -eq 0 -and
    -not $result.error -and $result.dispatches -eq 0 -and $result.calls -match 'actions/runs/100/artifacts') $result
$result = Invoke-Verify -Parameters @{ Wait = $true } -State ($state + @{ watchExits = @(7) })
Assert-Case 'returns the exit code of a finished failure' ($result.watches -eq 1 -and $result.exit -eq 7) $result
$result = Invoke-Verify -Parameters @{ Wait = $true } -State ($state + @{ watchExits = @(7); fail = 'api */actions/runs/100' })
Assert-Case 'keeps the failure when the status is unknown' ($result.watches -eq 1 -and $result.exit -eq 7) $result
$result = Invoke-Verify -Parameters @{ Wait = $true } -State ($state + @{ watchExits = @(7); unfinishedReads = 99 })
Assert-Case 'stops resuming after three retries' ($result.watches -eq 4 -and $result.exit -eq 7) $result

# A push run that is not listed yet is waited for, but only on branches that start one.
$result = Invoke-Verify -State @{ hiddenLookups = 2 }
Assert-Case 'waits for a new push run' ($result.dispatches -eq 0 -and $result.sleeps -eq 2) $result
$topic = @{ runs = @(New-Run ($dispatch + @{ head_branch = 'ci/topic' })) }
$result = Invoke-Verify -Parameters @{ Ref = 'ci/topic' } -State $topic
Assert-Case 'reuses a dispatch on a topic branch' ($result.dispatches -eq 0 -and
    $result.calls -match 'heads/ci%2Ftopic' -and $result.calls -match 'branch=ci%2Ftopic&') $result
$result = Invoke-Verify -Parameters @{ Ref = 'ci/topic' } -State @{ runs = @() }
Assert-Case 'does not wait on a topic branch' ($result.dispatches -eq 1 -and $result.sleeps -eq 0) $result

# Explicit choices.
$result = Invoke-Verify -Parameters @{ Fresh = $true }
Assert-Case '-Fresh ignores a usable run' ($result.dispatches -eq 1 -and -not $result.error -and
    $result.calls -notmatch 'git/ref|workflows/|run view' -and $result.calls -match 'actions/runs/900/jobs\?') $result
$result = Invoke-Verify -Parameters @{ SignedCandidate = $true } -State @{ prefix = 'Signed candidate' }
Assert-Case '-SignedCandidate always starts a signed run' ($result.dispatches -eq 1 -and -not $result.error -and
    $result.calls -match 'signed_candidate=true' -and $result.calls -notmatch 'git/ref|workflows/|run view' -and
    $result.output -match 'Started run 900 ') $result
$result = Invoke-Verify -Parameters @{ RunId = '123' }
Assert-Case '-RunId still shows full job details on demand' ($result.calls -match '^run view 123 ' -and
    $result.output -match 'run summary') $result
$result = Invoke-Verify -Parameters @{ RunId = '123'; Wait = $true }
Assert-Case '-RunId only follows that run' ($result.calls -match '^run watch 123 .*\nrun view 123 [^\n]*$') $result
foreach ($name in 'Fresh', 'SignedCandidate') {
    $result = Invoke-Verify -Parameters @{ RunId = '123'; $name = $true }
    Assert-Case "-RunId rejects -$name" ($result.error -match 'apply to a new dispatch' -and -not $result.calls) $result
}
$result = Invoke-Verify -Parameters @{ RunId = 'latest' }
Assert-Case '-RunId must be numeric' ($result.error -match 'must be a numeric' -and -not $result.calls) $result

# Lookup failures stop instead of dispatching on a guess.
$result = Invoke-Verify -Parameters @{ Ref = 'missing' } -State @{ fail = 'api */git/ref/*' }
Assert-Case 'explains an unknown branch' ($result.dispatches -eq 0 -and
    $result.error -match "Cannot read branch 'missing' in xntsO/Vendroid. Push it first") $result
foreach ($endpoint in 'runs[?]', 'jobs[?]', 'artifacts[?]') {
    $result = Invoke-Verify -State @{ fail = "api */$endpoint*" }
    Assert-Case "stops when $endpoint fails" ($result.dispatches -eq 0 -and $result.error -match 'GitHub CLI failed') $result
}
$result = Invoke-Verify -Parameters @{ Wait = $true } -State @{ runs = @(); dispatchedHead = 'b' * 40; laterHead = 'b' * 40 }
Assert-Case 'waits for its own run when the branch moves during dispatch' ($result.dispatches -eq 1 -and
    $result.calls -match 'run watch 900 ' -and $result.calls -notmatch 'run watch 100 ' -and
    -not $result.error -and $result.exit -eq 0 -and
    $result.output -match "Started run 900 for main at b{40}" -and
    $result.output -match "main moved from $tested during dispatch" -and $result.output -notmatch 'is now at') $result

Write-Host "$($script:checks - $script:failures) of $($script:checks) verify.ps1 cases passed."
if ($script:failures) { exit 1 }
exit 0
