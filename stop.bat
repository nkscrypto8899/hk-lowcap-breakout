# 停止 Background Dashboard（如仍在運行）
$ErrorActionPreference = "SilentlyContinue"
Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
  Where-Object { $_.CommandLine -like '*hk-lowcap-breakout*uvicorn*app:app*' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Write-Host "已停止（如有）"
