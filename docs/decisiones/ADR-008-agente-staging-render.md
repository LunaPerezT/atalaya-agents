# ADR-008 · Agente de staging en Render (provisional, sin coste)

- **Estado**: aceptada (provisional: solo staging, hasta contratar Workers Paid)
- **Fecha**: 2026-11-01

## Contexto

Cloudflare Containers exige el plan **Workers Paid**; la cuenta de Atalaya está en el plan
gratuito y la propietaria no quiere pagar todavía. El Worker gateway (Access, cookies, límites,
KV, Durable Objects SQLite) sí cabe en el plan gratuito. Hacía falta otro sitio gratuito para el
servicio del agente (imagen Docker de la fase 04) en staging.

Alternativas valoradas el 2026-11-01 (wiki y búsqueda): Render gratis (sin tarjeta), Google Cloud
Run (tarjeta; la ejecución en segundo plano exige facturación por instancia), VM Always Free de
Oracle (tarjeta, mucha operación), PythonAnywhere (sin Postgres, sin tareas de fondo ni Docker),
LangSmith Deployment (descartado en ADR-001), Hugging Face, Koyeb y Fly.io (ya sin plan gratuito
útil).

## Decisión

- **Staging**: el gateway habla con el agente por **HTTPS** en dos servicios web gratuitos de
  Render (región Frankfurt, imagen `services/agent/Dockerfile`, `render.yaml`):
  - `atalaya-agent-owner`: con las claves del propietario (AI Gateway, Tavily, Firecrawl).
  - `atalaya-agent-guest`: **sin ninguna** clave del propietario (SEC-06 se mantiene por
    separación de servicios en vez de por `envVars` por arranque).
- Cada servicio tiene **su propio** secreto de token interno (`INTERNAL_TOKEN_SECRET` y
  `INTERNAL_TOKEN_SECRET_GUEST` en el Worker): un compromiso del servicio de invitados no permite
  firmar tokens para el de propietario.
- En el Worker, `AGENT_BACKEND=render` sustituye el Durable Object `AgentContainer` por un
  cliente HTTP (`apps/gateway/src/agent/remote.ts`) que implementa la misma interfaz
  (`AgentContainerApi`). Producción sigue diseñada para Cloudflare Containers
  (`AGENT_BACKEND=container`, por defecto).

## Controles afectados (solo staging)

| Control | Con Containers | Con Render | Mitigación |
|---|---|---|---|
| SEC-27 sin ingreso público | Solo el DO | URL pública `*.onrender.com` | Token interno HS256 de 60 s obligatorio en `/internal/*` (401 opaco), secreto distinto por servicio; `/healthz` sin datos |
| SEC-60 egress con lista blanca | `allowedHosts` + `interceptHttps` | **Salida libre** | Las de ADR-007 (sin ejecución de código, hosts fijos en código, URLs validadas); staging sin datos reales |
| Un contenedor por ejecución | Sí | Una instancia por servicio; `ATALAYA_MAX_CONCURRENT_RUNS=1` | Ejecuciones de una en una; la bóveda se vacía al terminar cada una (fase 04) |
| Arranque | ~3 s | La instancia se duerme a los 15 min sin tráfico; despertar tarda decenas de segundos | Aceptable en staging; la reanudación tras dormirse usa el checkpoint (fase 04) |

## Consecuencias

- (+) Staging completo sin coste: ejecución real, ambos modos, ZAP y Access sobre el Worker.
- (+) El cambio en el gateway es un adaptador detrás de una interfaz ya existente.
- (−) Los criterios de la fase 05 sobre lista blanca de salida y arranque en frío **no se
  verifican en staging con Render**: quedan con la evidencia local (`wrangler dev` en WSL) hasta
  migrar a Containers.
- (−) Dos servicios más que mantener (variables en el panel de Render).
- **Salida**: contratar Workers Paid, poner `AGENT_BACKEND=container` en staging y retirar
  `render.yaml`.
