[CmdletBinding()]
param(
    [ValidateSet('Web', 'Worker', 'Redis', 'Migrate', 'Demo', 'Experiment', 'Test', 'Smoke')]
    [string] $Mode = 'Web',
    [string] $Profile,
    [string] $MemuraiPath,
    [string] $RedisDataDir,
    [ValidateRange(1, 65535)]
    [int] $Port = 8000,
    [int] $Seed = 42
)

$ErrorActionPreference = 'Stop'
if (-not $Profile) {
    $Profile = Join-Path $PSScriptRoot '.env.windows'
}
Push-Location -LiteralPath $PSScriptRoot
$previousProfile = $env:DISPOSAL_ENV_FILE
$previousEncoding = $env:PYTHONUTF8

try {
    if ($Mode -eq 'Redis') {
        if (-not $MemuraiPath) {
            $candidates = @(
                (Join-Path $env:LOCALAPPDATA 'EcoPark\Memurai\tools\memurai.exe'),
                (Join-Path $env:ProgramFiles 'Memurai\memurai.exe')
            )
            $MemuraiPath = $candidates | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
        }
        if (-not $MemuraiPath) {
            throw 'Memurai executable not found. See docs/WINDOWS.md or pass -MemuraiPath.'
        }
        if (-not $RedisDataDir) {
            $RedisDataDir = Join-Path $env:LOCALAPPDATA 'EcoPark\RedisData'
        }
        $redisExecutable = (Resolve-Path -LiteralPath $MemuraiPath).Path
        $redisData = [IO.Path]::GetFullPath($RedisDataDir)
        if (($redisExecutable + $redisData) -match '[^\x00-\x7f]') {
            throw 'Memurai 4.1.7 requires ASCII paths for background saves. Set -MemuraiPath and -RedisDataDir. See docs/WINDOWS.md.'
        }
        New-Item -ItemType Directory -Force -Path $redisData | Out-Null
        Push-Location -LiteralPath $redisData
        try {
            @(
                'bind 127.0.0.1',
                'protected-mode yes',
                'port 6379',
                'appendonly yes'
            ) | Set-Content -LiteralPath 'memurai-local.conf' -Encoding ASCII
            & $redisExecutable 'memurai-local.conf'
        }
        finally {
            Pop-Location
        }
        exit $LASTEXITCODE
    }

    $python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        throw 'Create the Python 3.11 virtual environment and install requirements.txt. See docs/WINDOWS.md.'
    }
    if (-not (Test-Path -LiteralPath $Profile -PathType Leaf)) {
        throw 'Create .env.windows from .env.windows.example. See docs/WINDOWS.md.'
    }
    $env:DISPOSAL_ENV_FILE = (Resolve-Path -LiteralPath $Profile).Path
    $env:PYTHONUTF8 = '1'

    switch ($Mode) {
        'Web' { & $python -m uvicorn app.main:app --host 127.0.0.1 --port $Port }
        'Worker' { & $python -m app.cli worker }
        'Migrate' {
            & $python -m alembic upgrade head
            if ($LASTEXITCODE -eq 0) { & $python -m alembic -x target=restore upgrade head }
        }
        'Demo' { & $python -m app.cli seed-demo --seed $Seed }
        'Experiment' { & $python -m app.cli experiment --seed $Seed --count 500 --output var/windows/experiment }
        'Test' {
            $testDirectory = Join-Path $PSScriptRoot ('var\windows\pytest-' + [Guid]::NewGuid().ToString('N'))
            New-Item -ItemType Directory -Force -Path (Split-Path -Parent $testDirectory) | Out-Null
            & $python -m pytest -q --tb=short --basetemp $testDirectory
        }
        'Smoke' { & $python -m scripts.browser_smoke }
    }
    exit $LASTEXITCODE
}
finally {
    $env:DISPOSAL_ENV_FILE = $previousProfile
    $env:PYTHONUTF8 = $previousEncoding
    Pop-Location
}
