param([string]$Mode)
$ErrorActionPreference = 'Continue'; $raw = 'https://raw.githubusercontent.com/avibe-bot/avibe'
function Bad($m) { Write-Host "BAD $m"; exit 1 }
function Ready { for ($i = 1; $i -le 90; $i++) { try { $r = (Invoke-WebRequest -UseBasicParsing -TimeoutSec 4 http://127.0.0.1:5123/ready).Content; if ($r -match '"ready":\s*true') { Write-Host "ready after $i $r"; return $true } } catch {}; Start-Sleep 2 }; return $false }
$env:Path = "$env:USERPROFILE\.local\bin;" + $env:Path; Write-Host "PowerShell $($PSVersionTable.PSVersion)"
if ($Mode -eq 'over') {
  $env:UV_EXCLUDE_NEWER = '2026-12-31T00:00:00Z'; Invoke-RestMethod https://avibe.bot/install.ps1 | Invoke-Expression; Remove-Item Env:UV_EXCLUDE_NEWER
  $v = (& vibe version) -join ' '; Write-Host $v; if ($v -notmatch '3\.2\.14') { Bad 'not 3.2.14 first' }
  & vibe start --no-open-browser; if (-not (Ready)) { Bad '3.2.14 not ready' }; 'keep' | Out-File "$env:USERPROFILE\.avibe\state\keep-me.txt"
}
Invoke-RestMethod "$raw/v3.3.0/install.ps1" | Invoke-Expression
$v = ((& vibe version) -join ' ').Trim(); Write-Host $v; if ($v -notmatch '3\.3\.0$') { Bad "version $v" }
if ($Mode -eq 'over') { & vibe restart; if (-not (Test-Path "$env:USERPROFILE\.avibe\state\keep-me.txt")) { Bad 'home changed' } } else { & vibe start --no-open-browser }
if (-not (Ready)) { Bad '3.3.0 not ready' }
if ((Invoke-WebRequest -UseBasicParsing http://127.0.0.1:5123/).Content -match '(?i)<html') { Write-Host page-ok } else { Bad page }
& vibe status | Select-Object -First 12; & vibe stop; Write-Host "RESULT GOOD $Mode"; exit 0
