# As an ordinary user of this machine, whose folders are asked of his own token: the environment comes from whoever started this.
param([string] $Base, [string] $Version)
$ErrorActionPreference = 'Stop'
$env:USERPROFILE = [Environment]::GetFolderPath('UserProfile'); $env:HOME = $env:USERPROFILE
$env:LOCALAPPDATA = [Environment]::GetFolderPath('LocalApplicationData'); $env:APPDATA = [Environment]::GetFolderPath('ApplicationData')
$env:TEMP = Join-Path $env:LOCALAPPDATA 'Temp'; $env:TMP = $env:TEMP; New-Item -ItemType Directory -Path $env:TEMP -Force | Out-Null
$env:USERNAME = [Environment]::UserName; $env:PYTHONUTF8 = '1'
& "$Base\v\Scripts\python.exe" "$Base\way\leg3win.py" "$Base\w" "$Base\old.exe" "$Base\new.exe" 3.2.14 $Version 2>&1 | ForEach-Object { "$_" } | Tee-Object -FilePath "$Base\w\out.txt"
exit $LASTEXITCODE
