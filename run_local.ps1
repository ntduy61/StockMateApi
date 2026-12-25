# StockMate API - Local development launcher (Phase 05 / Task 00 + R01.3)
#
# Nguyên tắc an toàn:
# - CHỈ dùng DB test local + secret local/test từ `.env.test` / `.env.local`.
# - KHÔNG đọc `.env` (production) và KHÔNG fallback khi thiếu cấu hình.
# - Ghi đè DB_* bằng biến môi trường trước khi import app ⇒ Database Safety Gate
#   thấy đúng cấu hình local.
# - Xoá cờ production + push credentials kế thừa từ shell.
# - Không in mật khẩu/secret ra console.
#
# Cách dùng:  powershell -ExecutionPolicy Bypass -File .\run_local.ps1

$ErrorActionPreference = 'Stop'
$apiRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$envTestPath = Join-Path $apiRoot '.env.test'
$envLocalPath = Join-Path $apiRoot '.env.local'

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
    Write-Error "Thiếu .env.test. Không fallback sang .env production. Sao chép .env.test.example và điền thông tin DB test."
    exit 2
}

# `.env.local` (nếu có) chỉ bổ sung/override cấu hình local — không phải .env.
$test = Read-EnvFile $envTestPath
$local = Read-EnvFile $envLocalPath

function Get-Setting {
    param([string]$Key)
    if ($local.ContainsKey($Key) -and $local[$Key]) { return $local[$Key] }
    if ($test.ContainsKey($Key) -and $test[$Key]) { return $test[$Key] }
    return ''
}

# --- Database: chỉ DB test local, cấu hình tường minh -------------------------
$env:APP_ENV = 'development'
$env:DEBUG = 'true'
$env:DB_HOST = '127.0.0.1'
$env:DB_PORT = Get-Setting 'STOCKMATE_TEST_DB_PORT'
$env:DB_NAME = 'stockmate_test_runtime'
$env:DB_USER = Get-Setting 'STOCKMATE_TEST_DB_USER'
$env:DB_PASSWORD = Get-Setting 'STOCKMATE_TEST_DB_PASSWORD'

# Không bao giờ kế thừa cấu hình production/push từ shell.
Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue
Remove-Item Env:STOCKMATE_ALLOW_PRODUCTION_DB -ErrorAction SilentlyContinue
Remove-Item Env:STOCKMATE_ALLOW_DB_HOSTS -ErrorAction SilentlyContinue
Remove-Item Env:EXPO_ACCESS_TOKEN -ErrorAction SilentlyContinue
Remove-Item Env:JWT_SECRET_KEY -ErrorAction SilentlyContinue

if (-not $env:DB_PORT) { $env:DB_PORT = '3306' }
if (-not $env:DB_PASSWORD) { Write-Error 'Thieu STOCKMATE_TEST_DB_PASSWORD trong .env.test/.env.local.'; exit 2 }
if (-not $env:DB_USER) { Write-Error 'Thieu STOCKMATE_TEST_DB_USER trong .env.test/.env.local.'; exit 2 }
if (-not ($env:DB_NAME.StartsWith('stockmate_test'))) { Write-Error 'DB_NAME local phai bat dau bang stockmate_test.'; exit 2 }

# --- JWT: secret dành riêng cho local/test (fail closed nếu thiếu) -----------
$env:JWT_SECRET_KEY = Get-Setting 'STOCKMATE_LOCAL_JWT_SECRET'
if (-not $env:JWT_SECRET_KEY) {
    Write-Error 'Thiếu STOCKMATE_LOCAL_JWT_SECRET (local/test) trong .env.test/.env.local. Không dùng JWT secret production.'
    exit 2
}
if ($env:JWT_SECRET_KEY.Length -lt 32) { Write-Error 'STOCKMATE_LOCAL_JWT_SECRET phải dài tối thiểu 32 ký tự.'; exit 2 }

$env:JWT_ALGORITHM = 'HS256'
$env:ACCESS_TOKEN_EXPIRE_MINUTES = '30'
$env:REFRESH_TOKEN_EXPIRE_DAYS = '30'
$env:ALLOW_LEGACY_TOKENS = 'true'

# --- Web HttpOnly refresh cookie (TASK 03 — WEB10) ---------------------------
# Mặc định: APP_ENV=development ⇒ cookie TỰ BẬT (không cần cấu hình).
# Muốn tắt tạm để kiểm thử chế độ cũ (sessionStorage): đặt trong shell
#   $env:WEB_AUTH_COOKIE_ENABLED='false'   hoặc  STOCKMATE_WEB_AUTH_COOKIE_ENABLED=false (.env.local)
$webCookie = Get-Setting 'STOCKMATE_WEB_AUTH_COOKIE_ENABLED'
if ($webCookie) {
    $env:WEB_AUTH_COOKIE_ENABLED = $webCookie
} elseif (-not $env:WEB_AUTH_COOKIE_ENABLED) {
    $env:WEB_AUTH_COOKIE_ENABLED = ''
}

$python = Join-Path $apiRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) { $python = 'python' }

Write-Host "[run_local] APP_ENV=$env:APP_ENV DB=$($env:DB_NAME) HOST=$($env:DB_HOST) JWT=local/test-only"
Push-Location $apiRoot
try {
    & $python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --log-level info
} finally {
    Pop-Location
}

