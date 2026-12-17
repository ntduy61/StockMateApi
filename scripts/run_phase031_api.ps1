# ============================================================
# Chạy backend TEST của Phase 03.1 trên MariaDB test local.
# ------------------------------------------------------------
# - Chỉ đọc StockMateApi/.env.test (gitignored), KHÔNG đọc .env.
# - Ép DB_* trỏ loopback + database prefix stockmate_test.
# - Token TTL có thể rút ngắn để kiểm thử refresh (chỉ môi trường test).
#
# Ví dụ:
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/run_phase031_api.ps1
#   powershell ... -File scripts/run_phase031_api.ps1 -Port 8000 -AccessTtlMinutes 2
# ============================================================
param(
  [int]$Port = 8000,
  [int]$AccessTtlMinutes = 30,
  [string]$Database = "stockmate_test_runtime"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$envFile = Join-Path $root ".env.test"
if (-not (Test-Path -LiteralPath $envFile)) {
  throw "Thiếu .env.test (xem .env.test.example)."
}
if ($Database -notlike "stockmate_test*") {
  throw "Database phải bắt đầu bằng stockmate_test (nhận: $Database)."
}

$values = @{}
Get-Content -LiteralPath $envFile -Encoding UTF8 | ForEach-Object {
  $line = $_.Trim()
  if ($line -and -not $line.StartsWith("#") -and $line.Contains("=")) {
    $idx = $line.IndexOf("=")
    $values[$line.Substring(0, $idx).Trim()] = $line.Substring($idx + 1).Trim()
  }
}

$hostDb = $values["STOCKMATE_TEST_DB_HOST"]
if ($hostDb -notin @("127.0.0.1", "localhost", "::1")) {
  throw "TỪ CHỐI: host $hostDb không phải loopback."
}

$env:APP_ENV = "development"
$env:DEBUG = "true"
$env:DB_HOST = $hostDb
$env:DB_PORT = $values["STOCKMATE_TEST_DB_PORT"]
$env:DB_NAME = $Database
$env:DB_USER = $values["STOCKMATE_TEST_DB_USER"]
$env:DB_PASSWORD = $values["STOCKMATE_TEST_DB_PASSWORD"]
$env:DATABASE_URL = ""
$env:JWT_SECRET_KEY = $values["STOCKMATE_TEST_JWT_SECRET"]
$env:ACCESS_TOKEN_EXPIRE_MINUTES = "$AccessTtlMinutes"
$env:REFRESH_TOKEN_EXPIRE_DAYS = "30"
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

Write-Output "[phase031] API test: host=127.0.0.1 port=$Port db=$Database ttl=${AccessTtlMinutes}m"

Set-Location -LiteralPath $root
& (Join-Path $root ".venv\Scripts\python.exe") -m uvicorn app.main:app `
  --host 127.0.0.1 --port $Port --log-level info
