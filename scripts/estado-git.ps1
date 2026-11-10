<#
.SYNOPSIS
  Guarda el estado de git (solo lectura) en _salidas\git-estado.txt para que Claude lo lea.
.EXAMPLE
  .\scripts\estado-git.ps1
#>
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$salidas = Join-Path $repo "_salidas"
New-Item -ItemType Directory -Force -Path $salidas | Out-Null
Push-Location $repo
try {
  $partes = @(
    "# Atalaya · estado de git ($((Get-Date).ToString('s')))",
    "## Rama",          (git branch --show-current),
    "## Estado",        (git status --short --branch | Out-String),
    "## Cambios (stat)",(git diff --stat | Out-String),
    "## Cambios preparados (stat)", (git diff --cached --stat | Out-String),
    "## Últimos commits", (git log --oneline -n 10 | Out-String)
  )
} finally { Pop-Location }
$destino = Join-Path $salidas "git-estado.txt"
Set-Content -Path $destino -Value ($partes -join "`n") -Encoding UTF8
Write-Host "Estado guardado en $destino. Dile a Claude: 'lee _salidas\git-estado.txt'" -ForegroundColor Green
