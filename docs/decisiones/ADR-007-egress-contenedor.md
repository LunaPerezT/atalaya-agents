# ADR-007 · Control de salida del contenedor del agente

- **Estado**: aceptada
- **Fecha**: 2026-11-01

## Contexto

SEC-60 pide que el contenedor solo pueda conectarse a una lista blanca de hosts (AI Gateway,
proveedores LLM, búsqueda/extracción, Supabase, LangSmith, fuentes MCP), para que un agente
manipulado o una dependencia comprometida no pueda sacar las claves del propietario ni hacer SSRF.

La documentación vigente de Cloudflare Containers (wiki `cloudflare-containers`) muestra que:

- la interceptación de salida solo cubre **HTTP (80) y HTTPS (443)**;
- con `enableInternet = false` se deniega todo lo demás, incluido **Postgres** (pooler de
  Supabase en 5432/6543), que el contenedor necesita para `run_events`, `reports` y el
  checkpointer;
- con `enableInternet = true`, los puertos distintos de 80/443 no pasan por la interceptación.

El agente no descarga páginas de empresas por su cuenta: `fetch_page` pide el contenido a
Tavily o Firecrawl. Abrir internet no añade capacidad al producto, solo superficie.

## Decisión

- `enableInternet = true`, `interceptHttps = true` y `allowedHosts` con la lista blanca exacta
  (sin comodines amplios). Todo el tráfico HTTP/HTTPS a otros hosts recibe HTTP 520.
- La lista blanca depende del modo: el propietario incluye AI Gateway y LangSmith; el invitado,
  el proveedor LLM directo y LangSmith solo si aportó clave.
- El contenedor confía en la CA efímera de Cloudflare con un paquete combinado en `/tmp`
  (`SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`): la imagen sigue siendo de solo lectura y no root.
- **Riesgo residual aceptado**: conexiones TCP a puertos distintos de 80/443 no se filtran. Se
  compensa con: sin ejecución de código ni shell en el agente (SEC-34), herramientas con hosts
  fijos en código, URLs validadas antes de llamar al proveedor, imagen sin compiladores ni `pip`,
  dependencias fijadas y escaneadas, y tokens del propietario de alcance mínimo y revocables.

## Alternativas descartadas

- **`enableInternet = false` y acceso a datos por HTTP a través del Worker** (Hyperdrive o
  PostgREST): reescribir el sink y el checkpointer de la fase 04 sobre una API propia. Mejor
  aislamiento, pero mucho trabajo y otra pieza que mantener. Reconsiderar si Cloudflare permite
  listas de puertos o TCP en la lista blanca.
- **Internet abierto sin lista blanca**: no cambia lo que el producto puede hacer y elimina la
  barrera contra la exfiltración de las claves del propietario.

## Consecuencias

- (+) SSRF y exfiltración por HTTP/HTTPS bloqueadas aunque el código del agente falle.
- (+) Sin cambios en la persistencia de la fase 04.
- (−) TCP en otros puertos sin filtrar (riesgo residual, revisar cuando Cloudflare lo permita).
- (−) Cada host nuevo (fuentes MCP de la fase 07) exige tocar la lista blanca y desplegar.
