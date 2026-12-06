<#
.SYNOPSIS
  One command to run everything: backend stack + RAG lab chat page + Flutter app.

.EXAMPLE
  ./run_all.ps1                 # Docker stack on the mock LLM; app opens in Chrome
  ./run_all.ps1 -Native         # real local LLM: services run natively (scripts/dev_native.ps1) next to Ollama
  ./run_all.ps1 -Device windows # run the app on another device
  ./run_all.ps1 -Down           # stop the backend and the lab chat page

  Needs: Docker Desktop running, Flutter on PATH. -Native also needs Ollama with qwen2.5:3b-instruct-q4_K_M
  (backend/SETUP_LOCAL_LLM.md). The in-app assistant uses recommendation-service (/v1/assistant): on the mock
  stack it answers with mock text, with -Native it answers with the real model.
  http://127.0.0.1:8090 is a lab page (scripts/rag_chat.py) that compares answers with and without retrieval.
#>
[CmdletBinding()]
param(
  [string]$Device = 'chrome',
  [switch]$Native,
  [switch]$Down
)
$ErrorActionPreference = 'Stop'
$Root = $PSScriptRoot
$Backend = Join-Path $Root 'backend'
$DevNative = Join-Path $Backend 'scripts\dev_native.ps1'
$Compose = @('-f', 'docker-compose.yml', '-f', 'docker-compose.chat.yml')
$ChatPid = Join-Path $Backend '.logs\chat.pid'

function Stop-Chat {
  if (Test-Path $ChatPid) {
    Stop-Process -Id ([int](Get-Content $ChatPid)) -Force -ErrorAction SilentlyContinue
    Remove-Item $ChatPid -Force
  }
}

Set-Location $Backend
if ($Down) {
  Stop-Chat
  if ($Native) { & $DevNative down } else { docker compose @Compose down }
  return
}

if ($Native) {
  & $DevNative up
  Write-Host '== ingest scheme documents'
  & $DevNative ingest
  $Retrieval = 'http://127.0.0.1:8004'
} else {
  Write-Host '== backend stack (Docker, mock LLM)'
  docker compose @Compose up --build -d --wait
  if ($LASTEXITCODE -ne 0) { throw 'docker compose failed (is Docker Desktop running?)' }
  Write-Host '== ingest scheme documents'
  docker compose @Compose exec -T ingestion-service python -m ingestion_service ingest
  if ($LASTEXITCODE -ne 0) { throw 'ingest failed' }
  $Retrieval = 'http://127.0.0.1:8014'
}

Write-Host '== RAG lab chat page :8090'
Stop-Chat
New-Item -ItemType Directory -Force (Join-Path $Backend '.logs') | Out-Null
$py = Join-Path $Backend '.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { $py = 'python' }
$chat = Start-Process -FilePath $py -ArgumentList 'scripts/rag_chat.py', '--retrieval', $Retrieval -WorkingDirectory $Backend `
  -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $Backend '.logs\chat.out.log') -RedirectStandardError (Join-Path $Backend '.logs\chat.log')
$chat.Id | Set-Content $ChatPid

Set-Location $Root
Write-Host '== Flutter app'
flutter pub get
flutter run -d $Device `
  --dart-define=RAG_API_URL=http://localhost:8000 `
  --dart-define=AUTH_API_URL=http://localhost:8006
