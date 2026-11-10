<#
.SYNOPSIS
  Prepara una sola vez el proyecto de Google Cloud de PRODUCCIÓN para el agente (ADR-012).

.DESCRIPTION
  Idempotente: se puede repetir. Crea, si faltan:
  - las APIs, el repositorio de imágenes `atalaya` y las cuentas de servicio:
    atalaya-agent-owner (ejecución del propietario), atalaya-agent-guest (ejecución del invitado) y
    atalaya-deploy (la que usa deploy-production.yml, sin acceso a secretos);
  - los secretos de Secret Manager, vacíos, con permiso de lectura solo para su cuenta de ejecución;
  - la federación de identidad para GitHub: pool `github`, proveedor `atalaya`, que solo acepta el
    entorno `production` de este repositorio.
  Con -CargarValores pide por teclado (sin eco) el valor de cada secreto que aún no tenga versión.
  Los valores no se escriben en disco ni en la salida; el agente recorta espacios y saltos de
  línea al leerlos (core/settings.py).

  No crea los servicios de Cloud Run: eso lo hace scripts\desplegar-cloud-run.ps1 -Entorno production.
  No toca la facturación: la alerta de presupuesto se pone en el panel (paneles-produccion.md §4).

.EXAMPLE
  .\scripts\preparar-gcp-produccion.ps1 -Proyecto atalaya-prod
  .\scripts\preparar-gcp-produccion.ps1 -Proyecto atalaya-prod -CargarValores
#>
param(
  [Parameter(Mandatory = $true)][string]$Proyecto,
  [string]$Region = "europe-west1",
  [string]$Repositorio = "LunaPerezT/atalaya-deep-agents",
  [switch]$CargarValores
)
$ErrorActionPreference = "Continue"

function Invoke-Gcloud {
  & gcloud @args
  if ($LASTEXITCODE -ne 0) { throw "gcloud ha fallado: $($args -join ' ')" }
}
function Test-Gcloud {
  & gcloud @args *> $null
  return $LASTEXITCODE -eq 0
}

Invoke-Gcloud config set project $Proyecto
$numero = & gcloud projects describe $Proyecto --format "value(projectNumber)"
if ($LASTEXITCODE -ne 0 -or -not $numero) { throw "No se ha podido leer el número del proyecto" }

Invoke-Gcloud services enable run.googleapis.com artifactregistry.googleapis.com `
  cloudbuild.googleapis.com secretmanager.googleapis.com iam.googleapis.com `
  iamcredentials.googleapis.com sts.googleapis.com

# --- Repositorio de imágenes
if (-not (Test-Gcloud artifacts repositories describe atalaya --location $Region)) {
  Invoke-Gcloud artifacts repositories create atalaya --repository-format docker --location $Region
}

# --- Cuentas de servicio
$cuentas = [ordered]@{
  "atalaya-agent-owner" = "Atalaya: agente del propietario (producción)"
  "atalaya-agent-guest" = "Atalaya: agente del invitado (producción, sin claves del propietario)"
  "atalaya-deploy"      = "Atalaya: despliegue desde GitHub Actions (sin acceso a secretos)"
}
foreach ($id in $cuentas.Keys) {
  if (-not (Test-Gcloud iam service-accounts describe "$id@$Proyecto.iam.gserviceaccount.com")) {
    Invoke-Gcloud iam service-accounts create $id --display-name $cuentas[$id]
  }
}
$saOwner = "atalaya-agent-owner@$Proyecto.iam.gserviceaccount.com"
$saGuest = "atalaya-agent-guest@$Proyecto.iam.gserviceaccount.com"
$saDeploy = "atalaya-deploy@$Proyecto.iam.gserviceaccount.com"

# --- Secretos: nombre -> cuentas que pueden leerlo
$secretos = [ordered]@{
  "atalaya-owner-internal-token" = @($saOwner)          # = INTERNAL_TOKEN_SECRET del Worker
  "atalaya-guest-internal-token" = @($saGuest)          # = INTERNAL_TOKEN_SECRET_GUEST del Worker
  "atalaya-database-url"         = @($saOwner, $saGuest) # agent_runtime, Session pooler, verify-full
  "atalaya-ai-gateway-token"     = @($saOwner)          # token Run de AI Gateway atalaya-prod
  "atalaya-tavily-api-key"       = @($saOwner)
  "atalaya-firecrawl-api-key"    = @($saOwner)          # opcional
  "atalaya-langsmith-api-key"    = @($saOwner)          # opcional (proyecto atalaya-prod)
}
foreach ($nombre in $secretos.Keys) {
  if (-not (Test-Gcloud secrets describe $nombre)) {
    Invoke-Gcloud secrets create $nombre --replication-policy user-managed --locations $Region `
      --labels "app=atalaya,entorno=production"
  }
  foreach ($sa in $secretos[$nombre]) {
    Invoke-Gcloud secrets add-iam-policy-binding $nombre --member "serviceAccount:$sa" `
      --role roles/secretmanager.secretAccessor --condition None --quiet --format none
  }
  if ($CargarValores) {
    $activa = & gcloud secrets versions list $nombre --filter "state=ENABLED" --limit 1 --format "value(name)" 2>$null
    if (-not $activa) {
      $seguro = Read-Host -AsSecureString "Valor de $nombre (Intro vacío = saltar)"
      $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($seguro)
      try {
        $valor = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
        if ($valor) {
          # Por la entrada estándar: el valor no queda en el historial ni en disco.
          $valor | & gcloud secrets versions add $nombre --data-file=- --format none
          if ($LASTEXITCODE -ne 0) { throw "No se ha podido guardar $nombre" }
          Write-Output "Guardado: $nombre"
        } else {
          Write-Output "Sin valor: $nombre"
        }
      } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
        Remove-Variable valor -ErrorAction SilentlyContinue
      }
    }
  }
}

# --- Permisos de la cuenta de despliegue: imagen nueva y revisión nueva, nada más
Invoke-Gcloud projects add-iam-policy-binding $Proyecto --member "serviceAccount:$saDeploy" `
  --role roles/run.developer --condition None --quiet --format none
Invoke-Gcloud artifacts repositories add-iam-policy-binding atalaya --location $Region `
  --member "serviceAccount:$saDeploy" --role roles/artifactregistry.writer --quiet --format none
foreach ($sa in $saOwner, $saGuest) {
  Invoke-Gcloud iam service-accounts add-iam-policy-binding $sa --member "serviceAccount:$saDeploy" `
    --role roles/iam.serviceAccountUser --quiet --format none
}

# --- Federación de identidad para GitHub (sin claves): solo el entorno production del repositorio
$sujeto = "repo:${Repositorio}:environment:production"
if (-not (Test-Gcloud iam workload-identity-pools describe github --location global)) {
  Invoke-Gcloud iam workload-identity-pools create github --location global `
    --display-name "GitHub Actions"
}
$condicion = "assertion.sub == '$sujeto'"
$mapeo = "google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.environment=assertion.environment"
if (-not (Test-Gcloud iam workload-identity-pools providers describe atalaya --location global --workload-identity-pool github)) {
  Invoke-Gcloud iam workload-identity-pools providers create-oidc atalaya --location global `
    --workload-identity-pool github --display-name "atalaya-deep-agents (production)" `
    --issuer-uri "https://token.actions.githubusercontent.com" `
    --attribute-mapping $mapeo --attribute-condition $condicion
} else {
  Invoke-Gcloud iam workload-identity-pools providers update-oidc atalaya --location global `
    --workload-identity-pool github --attribute-mapping $mapeo --attribute-condition $condicion
}
$pool = "projects/$numero/locations/global/workloadIdentityPools/github"
Invoke-Gcloud iam service-accounts add-iam-policy-binding $saDeploy `
  --member "principal://iam.googleapis.com/$pool/subject/$sujeto" `
  --role roles/iam.workloadIdentityUser --quiet --format none

Write-Output ""
Write-Output "Variables del entorno 'production' de GitHub (no son secretas):"
Write-Output "  GCP_PROJECT_ID   = $Proyecto"
Write-Output "  GCP_REGION       = $Region"
Write-Output "  GCP_WIF_PROVIDER = $pool/providers/atalaya"
Write-Output "  GCP_DEPLOY_SA    = $saDeploy"
Write-Output "  AGENT_OWNER_URL  = https://atalaya-agent-owner-prod-$numero.$Region.run.app"
Write-Output "  AGENT_GUEST_URL  = https://atalaya-agent-guest-prod-$numero.$Region.run.app"
Write-Output "Número de proyecto para wrangler.jsonc (REPLACE_GCP_PROJECT_NUMBER): $numero"
