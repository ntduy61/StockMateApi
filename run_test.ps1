# StockMate API - Test launcher (Phase 05 / Task 00 + R01.3)
#
# - APP_ENV=testing + DB_* từ `.env.test` (không đọc/không fallback `.env`).
# - JWT secret test bắt buộc (STOCKMATE_TEST_JWT_SECRET) — fail closed nếu thiếu.
# - Database Safety Gate sẽ chặn nếu cấu hình không phải DB test loopback.
# - Không in mật khẩu. Raw output do pytest xuất ra console.
#
# Cách dùng:  powershell -ExecutionPolicy Bypass -File .\run_test.ps1 -Args "-q"

param([string]$Args = "-q")

$ErrorActionPreference = 'Stop'
$apiRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$envTestPath = Join-Path $apiRoot '.env.test'

function Read-EnvFile {
    param([string]$Path)
    $values = @{}
    if (-not (Test-Path -LiteralPath $Path)) { return $values }
    foreach ($line in Get-Content -LiteralPath $Path -Encoding UTF8) {
        $trimmed = $line.Trim()
        if ($trimmed -eq '' -or $trimmed.StartsWith('#') -or -not $trimmed.Contains('=')) { continue }
        $idx = $trimmed.IndexOf('=')
        $key = $trimmed.Substring(0, $idx).Trim()
        $value = $trimmed.Substring($idx + 1).Trim()
        $value = $value.Trim([char]34).Trim([char]39)
        $values[$key] = $value
    }
    return $values
}

if (-not (Test-Path -LiteralPath $envTestPath)) {
    Write-Error "Thiếu .env.test — test không được fallback .env production."
    exit 2
}

$test = Read-EnvFile $envTestPath

$env:APP_ENV = 'testing'
$env:DB_HOST = '127.0.0.1'
$env:DB_PORT = $test['STOCKMATE_TEST_DB_PORT']
$env:DB_NAME = $test['STOCKMATE_TEST_DB_NAME']
$env:DB_USER = $test['STOCKMATE_TEST_DB_USER']
$env:DB_PASSWORD = $test['STOCKMATE_TEST_DB_PASSWORD']
Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue
Remove-Item Env:STOCKMATE_ALLOW_PRODUCTION_DB -ErrorAction SilentlyContinue
Remove-Item Env:STOCKMATE_ALLOW_DB_HOSTS -ErrorAction SilentlyContinue
Remove-Item Env:EXPO_ACCESS_TOKEN -ErrorAction SilentlyContinue

# JWT test bắt buộc từ .env.test — không fallback secret production/hard-code.
$env:JWT_SECRET_KEY = $test['STOCKMATE_TEST_JWT_SECRET']
if (-not $env:JWT_SECRET_KEY) {
    Write-Error 'Thiếu STOCKMATE_TEST_JWT_SECRET trong .env.test. Test fail closed (không dùng secret production).'
    exit 2
}
if ($env:JWT_SECRET_KEY.Length -lt 32) {
    Write-Error 'STOCKMATE_TEST_JWT_SECRET phải dài tối thiểu 32 ký tự.'
    exit 2
}
$env:JWT_ALGORITHM = 'HS256'
$env:JWT_EXPIRE_MINUTES = '60'

if (-not $env:DB_PORT) { $env:DB_PORT = '3306' }
if (-not $env:DB_PASSWORD) { Write-Error 'Thiếu STOCKMATE_TEST_DB_PASSWORD trong .env.test.'; exit 2 }
if (-not ($env:DB_NAME.StartsWith('stockmate_test'))) { Write-Error 'DB_NAME test phai bat dau bang stockmate_test.'; exit 2 }
if ($env:DB_NAME -like '*_runtime') { Write-Error 'Regression test không được dùng stockmate_test_runtime (bảo toàn dữ liệu QA).'; exit 2 }

$python = Join-Path $apiRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) { $python = 'python' }

Write-Host "[run_test] APP_ENV=$env:APP_ENV DB=$($env:DB_NAME) HOST=$($env:DB_HOST) JWT=test-only"
Push-Location $apiRoot
try {
    $argList = @('-m', 'pytest') + ($Args -split '\s+' | Where-Object { $_ })
    & $python @argList
    exit $LASTEXITCODE
} finally {
    Pop-Location
}

