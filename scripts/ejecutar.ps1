<#
.SYNOPSIS
  Ejecuta un comando y guarda su salida (redactada) para que Claude la lea desde Cowork.

.EXAMPLE
  .\scripts\ejecutar.ps1 -Nombre tests-agente -Directorio services\agent -- uv run pytest
  .\scripts\ejecutar.ps1 -Nombre lint -- pnpm lint
  .\scripts\ejecutar.ps1 -Nombre ts -- "pnpm install && pnpm lint && pnpm test"   # && entre comillas

.NOTES
  - Guarda en _salidas\<fecha>-<nombre>.txt y copia en _salidas\ultima.txt.
  - Redacta patrones de claves conocidos antes de escribir.
  - Si existe %USERPROFILE%\.atalaya\agent.env, expone su ruta en ATALAYA_ENV_FILE (no lo lee).
  - No ejecuta comandos de git que escriban (commit, push, etc.): eso lo hace la propietaria.
#>
# PositionalBinding=$false: everything that is not -Nombre/-Directorio goes to the command
# (otherwise a quoted command would bind positionally to -Directorio).
[CmdletBinding(PositionalBinding = $false)]
param(
  [Parameter(Mandatory = $true)][ValidatePattern('^[a-zA-Z0-9._-]{1,60}$')][string]$Nombre,
  [string]$Directorio = ".",
  [Parameter(ValueFromRemainingArguments = $true)][string[]]$Comando
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$salidas = Join-Path $repo "_salidas"
New-Item -ItemType Directory -Force -Path $salidas | Out-Null

# Some PowerShell versions pass the '--' marker through: drop it.
$Comando = @($Comando | Where-Object { $_ -ne '--' })
if (-not $Comando -or $Comando.Count -eq 0) { throw "Indica el comando después de '--'." }
$linea = ($Comando -join " ").Trim()

# Bloqueo de git con escritura (acuerdo de trabajo: commit y push los hace la propietaria)
if ($linea -match '^\s*git\s+(add|commit|push|merge|rebase|reset|revert|tag|cherry-pick|stash|clean|remote)\b') {
  throw "Comando de git bloqueado por el acuerdo de trabajo: hazlo tú manualmente."
}

# Directorio de trabajo, siempre dentro del repo
$dir = (Resolve-Path (Join-Path $repo $Directorio)).Path
if (-not $dir.StartsWith($repo, [System.StringComparison]::OrdinalIgnoreCase)) {
  throw "El directorio debe estar dentro del repositorio."
}

# Secretos fuera de la carpeta del proyecto (docs/08-claude-desktop.md §6)
$envFile = Join-Path $env:USERPROFILE ".atalaya\agent.env"
if (Test-Path $envFile) { $env:ATALAYA_ENV_FILE = $envFile }

$inicio = Get-Date
Push-Location $dir
try {
  # UTF-8 end to end (otherwise check marks and accents arrive garbled from cmd).
  $codificacionPrevia = [Console]::OutputEncoding
  [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
  $salida = & cmd /c "chcp 65001 >nul && $linea 2>&1"
  $codigo = $LASTEXITCODE
} finally {
  if ($codificacionPrevia) { [Console]::OutputEncoding = $codificacionPrevia }
  Pop-Location
}
$duracion = [math]::Round(((Get-Date) - $inicio).TotalSeconds, 1)

$texto = ($salida | Out-String)

# Redacción de secretos (misma lista base que services/agent/security/redact.py)
$patrones = @(
  'sk-ant-[A-Za-z0-9_\-]{10,}',
  'sk-(proj-)?[A-Za-z0-9_\-]{20,}',
  'tvly-[A-Za-z0-9_\-]{10,}',
  'fc-[A-Za-z0-9]{20,}',
  'ak-[A-Za-z0-9]{16,}',          # Moonshot/Kimi key id echoed in provider errors
  'lsv2_[A-Za-z0-9_]{20,}',
  'sb_(secret|publishable)_[A-Za-z0-9_\-]{10,}',
  'AIza[0-9A-Za-z_\-]{30,}',
  'gh[pousr]_[A-Za-z0-9]{30,}',
  'eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}',
  '(?i)(authorization|x-api-key|api[_-]?key|password|secret|token)\s*[:=]\s*\S+'
)
foreach ($p in $patrones) {
  $texto = [regex]::Replace($texto, $p, '[REDACTADO]')
  $linea = [regex]::Replace($linea, $p, '[REDACTADO]')  # the command line is written too
}

$marca = $inicio.ToString("yyyyMMdd-HHmmss")
$cabecera = @"
# Atalaya · salida de ejecución
nombre: $Nombre
comando: $linea
directorio: $dir
inicio: $($inicio.ToString("s"))
duracion_s: $duracion
codigo_salida: $codigo
---
"@
$contenido = $cabecera + "`n" + $texto
$archivo = Join-Path $salidas "$marca-$Nombre.txt"
Set-Content -Path $archivo -Value $contenido -Encoding UTF8
Set-Content -Path (Join-Path $salidas "ultima.txt") -Value $contenido -Encoding UTF8

$color = if ($codigo -eq 0) { "Green" } else { "Red" }
Write-Host "[$Nombre] código $codigo en $duracion s → $archivo" -ForegroundColor $color
Write-Host "Dile a Claude: 'hecho, lee _salidas\ultima.txt'"
exit $codigo
