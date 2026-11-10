<#
.SYNOPSIS
  Construye la imagen del agente y crea o reconfigura su servicio de Cloud Run (ADR-011, ADR-012).

.DESCRIPTION
  No contiene secretos.
  - Staging (por defecto): las variables, secretos incluidos, vienen de un archivo fuera del proyecto
    (%USERPROFILE%\.atalaya\cloudrun-owner.yaml), como hasta ahora (ADR-011).
  - Producción (-Entorno production): el archivo solo lleva configuración NO secreta
    (scripts/plantillas/cloudrun-<modo>-prod.ejemplo.yaml). Los secretos se referencian en Secret
    Manager (los crea scripts/preparar-gcp-produccion.ps1) y el servicio corre con su propia cuenta
    de servicio. Úsalo para crear los servicios la primera vez o para cambiar su configuración; los
    despliegues de código de producción los hace deploy-production.yml, que solo cambia la imagen.

.EXAMPLE
  .\scripts\desplegar-cloud-run.ps1 -Proyecto atalaya-staging
.EXAMPLE
  .\scripts\desplegar-cloud-run.ps1 -Proyecto atalaya-prod -Entorno production -Modo owner
  .\scripts\desplegar-cloud-run.ps1 -Proyecto atalaya-prod -Entorno production -Modo guest
#>
param(
  [Parameter(Mandatory = $true)][string]$Proyecto,
  [ValidateSet("staging", "production")][string]$Entorno = "staging",
  [ValidateSet("owner", "guest")][string]$Modo = "owner",
  [string]$Region = "europe-west1",
  [string]$Servicio = "",
  [string]$Variables = ""
)
# gcloud escribe su progreso en stderr: con "Stop", PowerShell 5.1 lo trataría como un fallo. Cada
# llamada se comprueba por su código de salida.
$ErrorActionPreference = "Continue"

function Invoke-Gcloud {
  & gcloud @args
  if ($LASTEXITCODE -ne 0) { throw "gcloud ha fallado: $($args -join ' ')" }
}

$produccion = $Entorno -eq "production"
if (-not $Servicio) {
  $Servicio = if ($produccion) { "atalaya-agent-$Modo-prod" } else { "atalaya-agent-$Modo" }
}
if (-not $Variables) {
  $sufijo = if ($produccion) { "-prod" } else { "" }
  $Variables = "$env:USERPROFILE\.atalaya\cloudrun-$Modo$sufijo.yaml"
}
if (-not (Test-Path $Variables)) { throw "No existe el archivo de variables: $Variables" }

# Variable de entorno -> secreto de Secret Manager (ADR-012). Los opcionales solo se enlazan si
# tienen una versión activa; los obligatorios hacen fallar el despliegue si faltan.
$secretosOwner = [ordered]@{
  "ATALAYA_INTERNAL_TOKEN_SECRET" = @("atalaya-owner-internal-token", $true)
  "ATALAYA_DATABASE_URL"          = @("atalaya-database-url", $true)
  "ATALAYA_AI_GATEWAY_TOKEN"      = @("atalaya-ai-gateway-token", $true)
  "TAVILY_API_KEY"                = @("atalaya-tavily-api-key", $true)
  "FIRECRAWL_API_KEY"             = @("atalaya-firecrawl-api-key", $false)
  "LANGSMITH_API_KEY"             = @("atalaya-langsmith-api-key", $false)
}
$secretosGuest = [ordered]@{
  "ATALAYA_INTERNAL_TOKEN_SECRET" = @("atalaya-guest-internal-token", $true)
  "ATALAYA_DATABASE_URL"          = @("atalaya-database-url", $true)
}

if ($produccion) {
  # En producción el archivo de variables no puede llevar secretos: van en Secret Manager.
  $nombres = Get-Content $Variables | ForEach-Object {
    if ($_ -match '^\s*([A-Za-z0-9_]+)\s*:') { $Matches[1] }
  }
  $prohibidos = @($secretosOwner.Keys) + @("KIMI_API_KEY", "PORT")
  $mal = $nombres | Where-Object { $prohibidos -contains $_ }
  if ($mal) { throw "Quita del archivo de variables (van en Secret Manager o los reserva Cloud Run): $($mal -join ', ')" }
  if ($Modo -eq "guest") {
    # SEC-06: el servicio de invitado no lleva nada del propietario.
    $delPropietario = $nombres | Where-Object { $_ -like "ATALAYA_AI_GATEWAY*" -or $_ -like "ATALAYA_SUMMARY*" -or $_ -eq "ATALAYA_LANGSMITH_PROJECT" }
    if ($delPropietario) { throw "El servicio de invitado no puede llevar configuración del propietario: $($delPropietario -join ', ')" }
  }
}

$repo = "atalaya"
$version = (git rev-parse --short HEAD)
$imagen = "$Region-docker.pkg.dev/$Proyecto/$repo/agent:$version"

Invoke-Gcloud config set project $Proyecto
Invoke-Gcloud services enable run.googleapis.com artifactregistry.googleapis.com cloudbuild.googleapis.com

# Cloud Build corre con la cuenta de servicio por defecto, que en proyectos nuevos no puede leer el
# código subido, escribir registros ni guardar la imagen.
$numero = & gcloud projects describe $Proyecto --format "value(projectNumber)"
if ($LASTEXITCODE -ne 0 -or -not $numero) { throw "No se ha podido leer el número del proyecto" }
foreach ($rol in "roles/storage.objectViewer", "roles/logging.logWriter", "roles/artifactregistry.writer") {
  Invoke-Gcloud projects add-iam-policy-binding $Proyecto `
    --member "serviceAccount:$numero-compute@developer.gserviceaccount.com" `
    --role $rol --condition None --quiet --format none
}

$existentes = & gcloud artifacts repositories list --location $Region --format "value(name)"
if ($LASTEXITCODE -ne 0) { throw "No se han podido listar los repositorios de imágenes" }
if (-not ($existentes | Where-Object { $_ -match "/$repo$" -or $_ -eq $repo })) {
  Invoke-Gcloud artifacts repositories create $repo --repository-format docker --location $Region
}

# Contexto services/: el Dockerfile copia también los servidores MCP. Ver services/.gcloudignore.
Invoke-Gcloud builds submit services --config scripts/cloudbuild-agent.yaml --substitutions "_IMAGE=$imagen"

# Una sola instancia: las ejecuciones viven en memoria y el flujo debe llegar a la misma.
# CPU siempre asignada: el agente trabaja en segundo plano, fuera de las peticiones.
$opciones = @(
  "run", "deploy", $Servicio,
  "--image", $imagen,
  "--region", $Region,
  "--env-vars-file", $Variables,
  "--allow-unauthenticated",
  "--no-cpu-throttling",
  "--cpu", "1",
  "--memory", "1Gi",
  "--min-instances", "0",
  "--max-instances", "1",
  "--concurrency", "40",
  "--timeout", "3600",
  "--port", "8080",
  "--labels", "entorno=$Entorno,modo=$Modo"
)

if ($produccion) {
  $mapa = if ($Modo -eq "owner") { $secretosOwner } else { $secretosGuest }
  $enlaces = @()
  foreach ($variable in $mapa.Keys) {
    $secreto, $obligatorio = $mapa[$variable]
    $activa = & gcloud secrets versions list $secreto --filter "state=ENABLED" --limit 1 --format "value(name)" 2>$null
    if ($LASTEXITCODE -eq 0 -and $activa) {
      $enlaces += "$variable=${secreto}:latest"
    } elseif ($obligatorio) {
      throw "El secreto $secreto no tiene ninguna versión activa (scripts\preparar-gcp-produccion.ps1 -CargarValores)"
    } else {
      Write-Output "Opcional sin valor, no se enlaza: $secreto"
    }
  }
  $opciones += @(
    "--set-secrets", ($enlaces -join ","),
    "--service-account", "atalaya-agent-$Modo@$Proyecto.iam.gserviceaccount.com"
  )
}

Invoke-Gcloud @opciones

$url = (& gcloud run services describe $Servicio --region $Region --format "value(status.url)")
if ($LASTEXITCODE -ne 0 -or -not $url) { throw "No se ha podido leer la URL del servicio" }
# URL determinista (ADR-012): es la que va en AGENT_*_URL de wrangler.jsonc.
$determinista = "https://$Servicio-$numero.$Region.run.app"
Invoke-Gcloud run services update $Servicio --region $Region `
  --update-env-vars "ATALAYA_PUBLIC_URL=$determinista,ATALAYA_APP_VERSION=$version"

$salud = Invoke-WebRequest -UseBasicParsing -TimeoutSec 120 -ErrorAction Stop "$determinista/health"
Write-Output "Salud: $($salud.StatusCode)"
Write-Output "URL del agente (AGENT_$($Modo.ToUpper())_URL): $determinista"
