#requires -Version 5.1
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Resolve-Path (Join-Path $ScriptDir "..")

function Invoke-CheckedStep {
    param(
        [Parameter(Mandatory = $true)][string]$Exe,
        [Parameter(Mandatory = $true)][string[]]$Args
    )
    & $Exe @Args
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed with exit code $LASTEXITCODE`: $Exe $($Args -join ' ')"
    }
}

Push-Location $RepoRoot
try {
    Write-Host "==> [1/5] ruff check"
    Invoke-CheckedStep -Exe "uv" -Args @("run", "--frozen", "ruff", "check", ".")

    Write-Host "==> [2/5] mypy (optional)"
    $MypyCmd = Get-Command mypy -ErrorAction SilentlyContinue
    $UvxCmd = Get-Command uvx -ErrorAction SilentlyContinue
    if ($null -ne $MypyCmd) {
        Invoke-CheckedStep -Exe $MypyCmd.Source -Args @("--python-version", "3.11", "--ignore-missing-imports", "--follow-imports=silent", "src/research_intel")
    } elseif ($null -ne $UvxCmd) {
        Invoke-CheckedStep -Exe $UvxCmd.Source -Args @("--from", "mypy", "mypy", "--python-version", "3.11", "--ignore-missing-imports", "--follow-imports=silent", "src/research_intel")
    } else {
        Write-Host "[SKIP] mypy not found on PATH or via uvx"
    }

    Write-Host "==> [3/5] pytest"
    Invoke-CheckedStep -Exe "uv" -Args @("run", "--frozen", "pytest", "-q")

    Write-Host "==> [4/5] ri compile-roles --check --json"
    Invoke-CheckedStep -Exe "uv" -Args @("run", "--frozen", "ri", "compile-roles", "--check", "--json")

    Write-Host "==> [5/5] ri sync-adapters --check --json"
    Invoke-CheckedStep -Exe "uv" -Args @("run", "--frozen", "ri", "sync-adapters", "--check", "--json")

    Write-Host "[OK] All local verification gates passed."
} finally {
    Pop-Location
}
