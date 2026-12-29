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
        status = 'completed'; conclusion = 'success'; run_started_at = '2026-12-29T10:00:00Z'
        display_title = "Build and test $tested"
    }
    foreach ($key in $With.Keys) { $value[$key] = $With[$key] }
    $value
}

function New-Job { param($Name, $Conclusion = 'success') @{ name = $Name; conclusion = $Conclusion } }

function New-Artifact { param($Name, $Expired = $false) @{ name = $Name; expired = $Expired } }

# The fakes share $mock by reference. verify.ps1 calls them from its own scopes.
function Start-Sleep { $mock.sleeps++ }

function gh {
    $call = $args -join ' '
    $mock.calls += $call
    $global:LASTEXITCODE = 0
    if ($mock.fail -and $call -like $mock.fail) { $global:LASTEXITCODE = 1; return }
    switch -Wildcard ($call) {
        'api repos/xntsO/Vendroid/git/ref/heads/*' { return ConvertTo-Json @{ object = @{ sha = $mock.head } } }
        'api *workflows/build-test-debug.yml/runs[?]*' {
            $mock.lookups++
            $visible = @(if ($mock.lookups -gt $mock.hiddenLookups) { $mock.runs })
            return ConvertTo-Json @{ workflow_runs = $visible } -Depth 5
        }
        'api */attempts/1/jobs[?]*' { return ConvertTo-Json @{ jobs = @($mock.jobs) } -Depth 5 }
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
        head = $tested; dispatchedHead = $tested; prefix = 'Build and test'
        runs = @(New-Run); final = New-Run
        jobs = @((New-Job $gateJob), (New-Job 'Signed Vendroid APK' 'skipped'),
            (New-Job 'Encrypt existing signing key for Google Play' 'skipped'))
        artifacts = @($evidence | ForEach-Object { New-Artifact $_ })
    }
    foreach ($key in $State.Keys) { $mock[$key] = $State[$key] }
    $failure = $null
    $lines = @()
    $global:LASTEXITCODE = 0
    try { $lines = & $verify @Parameters *>&1 | ForEach-Object { "$_" } } catch { $failure = "$_" }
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

$dispatch = @{ event = 'workflow_dispatch'; display_title = 'Build and test 0123abc' }
$later = @{ id = 200; run_number = 2; run_started_at = '2026-12-29T11:00:00Z' }
$running = @{ status = 'in_progress'; conclusion = $null }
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
        $result.output -match "Reusing passed run 100 for main at $tested" -and $result.watches -eq 0 -and
        $result.calls -match 'run view 100 ') $result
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
    'only a signed pass' = @{ runs = @(New-Run $signed) }
    'only a running signed build' = @{ runs = @(New-Run ($signed + $running)) }
    'a passed rerun' = @{ runs = @(New-Run @{ run_attempt = 2 }) }
    'a running rerun' = @{ runs = @(New-Run ($running + @{ run_attempt = 2 })) }
    'a missing gate' = @{ jobs = @(New-Job 'Build test APK (stable)') }
    'a skipped gate' = @{ jobs = @(New-Job $gateJob 'skipped') }
    'an executed signing job' = @{ jobs = @((New-Job $gateJob), (New-Job 'Signed Vendroid APK')) }
    'a key export' = @{ jobs = @((New-Job $gateJob), (New-Job 'Encrypt existing signing key for Google Play')) }
    'no artifacts' = @{ artifacts = @() }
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
        $result.calls -notmatch 'signed_candidate' -and $result.calls -match 'run view 900 ') $result
}

# Work in progress is followed, then checked again when it finishes.
$state = @{ runs = @((New-Run), (New-Run ($running + $dispatch + @{ run_started_at = '2026-12-29T11:00:00Z' }))) }
$result = Invoke-Verify -Parameters @{ Wait = $true } -State $state
Assert-Case 'follows a running match' ($result.dispatches -eq 0 -and -not $result.error -and
    $result.output -match 'Following unfinished run 100 ' -and $result.calls -match 'run watch 100 ' -and
    $result.calls -match 'actions/runs/100/artifacts') $result
$result = Invoke-Verify -Parameters @{ Wait = $true } -State ($state + @{ artifacts = @() })
Assert-Case 'rejects a followed run without evidence' ($result.dispatches -eq 0 -and
    $result.error -match 'Run 100 cannot be used as validation: its evidence is missing') $result
$result = Invoke-Verify -Parameters @{ Wait = $true } -State ($state + @{ final = New-Run @{ run_attempt = 2 } })
Assert-Case 'rejects a followed run that was rerun' ($result.error -match 'it was rerun') $result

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
Assert-Case '-Fresh ignores a usable run' ($result.dispatches -eq 1 -and $result.calls -notmatch '(?m)^api ') $result
$result = Invoke-Verify -Parameters @{ SignedCandidate = $true } -State @{ prefix = 'Signed candidate' }
Assert-Case '-SignedCandidate always starts a signed run' ($result.dispatches -eq 1 -and -not $result.error -and
    $result.calls -match 'signed_candidate=true' -and $result.calls -notmatch '(?m)^api ' -and
    $result.output -match 'Started run 900 ') $result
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
$result = Invoke-Verify -Parameters @{ Wait = $true } -State @{ runs = @(); dispatchedHead = 'b' * 40 }
Assert-Case 'waits for its own run when the branch moves during dispatch' ($result.dispatches -eq 1 -and
    $result.calls -match 'run watch 900 ' -and $result.calls -notmatch 'run watch 100 ' -and
    -not $result.error -and $result.exit -eq 0 -and
    $result.output -match "Started run 900 for main at b{40}" -and
    $result.output -match "main moved from $tested during dispatch") $result

Write-Host "$($script:checks - $script:failures) of $($script:checks) verify.ps1 cases passed."
if ($script:failures) { exit 1 }
exit 0
