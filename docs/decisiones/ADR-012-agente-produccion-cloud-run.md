# ADR-012 · Agente de producción en Cloud Run, con Secret Manager y despliegue sin claves

- **Estado**: aceptada
- **Fecha**: 2026-11-10
- **Sustituye en parte a**: ADR-009, solo en la parte del agente (los dos servicios de Render de
  producción y sus *deploy hooks*). Lo demás de ADR-009 sigue vigente: `workers.dev`, CAPTCHA de
  prueba, Access solo en `/admin` e invitados apagados por defecto.
- **Amplía**: ADR-011, que solo cubría el servicio de propietario de staging.

## Contexto

ADR-009 llevó el agente de producción a dos servicios gratuitos de Render. Staging abandonó Render
para el propietario (ADR-011) porque no terminaba ningún análisis, por tres motivos:
- la CPU (0,15) se agotaba;
- hubo reinicios sin causa registrada;
- el servicio se apagaba a los 15 minutos.

Con la misma imagen en Cloud Run, Mercadona se completó de principio a fin. La propietaria decidió el
2026-11-10 que producción va en Cloud Run.

## Decisión

### Servicios
- Dos servicios en un **proyecto de Google Cloud propio de producción**, distinto del de staging, en
  `europe-west1`: `atalaya-agent-owner-prod` y `atalaya-agent-guest-prod`. Llevan la misma
  configuración que staging:
  - 1 vCPU y 1 GiB;
  - CPU siempre asignada (`--no-cpu-throttling`);
  - entre 0 y 1 instancias, con 60 min por petición;
  - `ATALAYA_MAX_CONCURRENT_RUNS=1`.
- El de invitado no lleva **ninguna** clave del propietario (SEC-06). El despliegue comprueba sus
  nombres de variable antes de terminar.
- Cada servicio corre con su propia cuenta de servicio (`atalaya-agent-owner@…` y
  `atalaya-agent-guest@…`), que solo puede leer sus secretos.

### Secretos
- Todos los valores secretos están en **Secret Manager**: token interno, cadena de `agent_runtime`,
  token de AI Gateway, Tavily, Firecrawl y LangSmith. Cloud Run los inyecta como variables
  (`--set-secrets`).
- La configuración no secreta (URL de AI Gateway, precios, modelos de compactación…) va como
  variables del servicio.
- Nada de esto pasa por GitHub. Esto cierra, para producción, la deuda de ADR-011.

### Creación y despliegue
- **Creación una sola vez, a mano**: `scripts/preparar-gcp-produccion.ps1` y después
  `scripts/desplegar-cloud-run.ps1 -Entorno production`, que la propietaria ejecuta desde su PC.
- **Despliegues siguientes, solo desde `deploy-production.yml`** (SEC-71). El workflow:
  - se identifica en Google Cloud con **federación de identidad** (OIDC de GitHub → Workload
    Identity Federation). No hay ninguna clave de cuenta de servicio en GitHub;
  - el proveedor solo acepta tokens cuyo `sub` sea
    `repo:LunaPerezT/atalaya-deep-agents:environment:production`;
  - construye la imagen del commit, la sube a Artifact Registry y cambia **solo la imagen** de los
    dos servicios (`gcloud run deploy --image`). Cloud Run conserva el resto de la configuración de
    la revisión anterior;
  - la cuenta de despliegue tiene `roles/run.developer`, `roles/artifactregistry.writer` y
    `roles/iam.serviceAccountUser` sobre las dos cuentas de ejecución. No puede leer secretos.
- **Sin autenticación de Cloud Run** (`--allow-unauthenticated`), como en staging. La URL es pública
  y la protege el token interno HS256 de 60 s, con un secreto distinto por servicio y por entorno
  (SEC-27, igual que ADR-008/009).
- **Comprobación de salud por `/health`**: Cloud Run reserva rutas terminadas en `z` (ADR-011).
- **URL determinista** `https://<servicio>-<número de proyecto>.europe-west1.run.app`: se conoce
  antes de crear el servicio y va en `AGENT_OWNER_URL` / `AGENT_GUEST_URL` de `env.production`.

## Alternativas descartadas

- **Seguir en Render (ADR-009)**: no termina análisis reales.
- **Clave JSON de una cuenta de servicio en GitHub**: es un secreto de larga duración que da acceso
  a todo el proyecto. La federación no deja nada que filtrar.
- **`google-github-actions/auth`**: sería una Action de terceros más que fijar y vigilar. `gcloud`
  ya viene en `ubuntu-24.04` y crea la configuración federada con
  `iam workload-identity-pools create-cred-config` a partir del token OIDC del job.
- **Desplegar también la configuración desde CI**: obligaría a dar a la cuenta de despliegue acceso a
  los secretos o a duplicar la configuración en el workflow. Los cambios de configuración son raros
  y se hacen con el script.
- **Cloud Run con autenticación IAM y el Worker firmando identidades de Google**: es más seguro, pero
  exige una cuenta de servicio y la firma de JWT de Google en el Worker. Queda para la salida
  definitiva (Containers o IAM).

## Consecuencias

- (+) Producción con la misma plataforma que ya completa análisis en staging.
- (+) Sin secretos del agente en paneles de terceros ni en GitHub. Rotar un secreto es añadir una
  versión en Secret Manager y redesplegar (runbook P3).
- (+) Worker y agente salen del mismo commit con una sola confirmación.
- (−) Pide cuenta de facturación con tarjeta en el proyecto de producción. Hay que fijar una
  **alerta de presupuesto** en la cuenta de facturación (`docs/demo/paneles-produccion.md` §4). El
  nivel gratuito de Cloud Run es por cuenta de facturación y lo comparten staging y producción.
- (−) Con la CPU siempre asignada, cada análisis consume CPU hasta que la instancia se apaga tras un
  rato sin peticiones. Hay que vigilar el uso mensual.
- (−) Una sola instancia por servicio: un segundo análisis simultáneo espera o recibe un 503, como
  con Render.
- (−) `render.production.yaml` y los secretos `RENDER_DEPLOY_HOOK_*` dejan de usarse. Los servicios de
  Render de producción se suspenden y se borran tras el primer despliegue en Cloud Run.
- La lista blanca de egress (SEC-60) sigue aceptada como en ADR-007/009: Cloud Run no restringe la
  salida sin VPC. La compensación es la misma: sin ejecución de código, hosts fijos en código y
  `validate_public_url`.

## Salida

Con Workers Paid, `AGENT_BACKEND=container` en producción y se retiran los servicios de Cloud Run
(cierra SEC-27 y SEC-60 tal como se diseñaron).
