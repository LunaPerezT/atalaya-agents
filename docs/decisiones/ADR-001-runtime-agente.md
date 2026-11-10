# ADR-001 · Runtime del agente: FastAPI propio en Cloudflare Containers

- **Estado**: aceptada
- **Fecha**: 2026-10-29

## Contexto

El agente es Python (`deepagents` sobre LangGraph). Cloudflare Workers ejecuta JavaScript y
WebAssembly, no un servicio Python con estas dependencias. El proyecto debe desplegarse en
Cloudflare + Supabase.

Opciones evaluadas:

1. **Agent Server de LangGraph autoalojado (standalone)**: listo para producción, pero
   requiere licencia de LangSmith, Redis y Postgres propios, y la propia documentación
   desaconseja ejecutarlo en entornos serverless.
2. **LangSmith Deployment (cloud gestionado)**: lo más sencillo para el runtime, pero saca
   el agente de Cloudflare, añade otro perímetro y otro plan de pago.
3. **Servicio FastAPI propio en Cloudflare Containers**: los contenedores son GA desde
   abril de 2026, admiten cualquier lenguaje, se controlan desde un Worker mediante un
   Durable Object y permiten interceptar y filtrar el tráfico saliente.

## Decisión

Opción 3. Un servicio FastAPI que usa las librerías open source (`deepagents`, `langgraph`,
`langgraph-checkpoint-postgres`), empaquetado en una imagen Docker y desplegado como
Cloudflare Container. **Una instancia por ejecución**, identificada por `run_id`.

## Consecuencias

- (+) Todo en Cloudflare; el contenedor no tiene ingreso público; egress filtrable.
- (+) Aislamiento fuerte entre ejecuciones (claves de invitado).
- (+) Control total del protocolo de eventos, la redacción y la persistencia.
- (−) Implementamos nosotros lo que el Agent Server da hecho: cola de ejecuciones,
  reconexión, cancelación. Alcance acotado porque solo hay un tipo de ejecución.
- (−) Arranque en frío por ejecución. Mitigación: indicador en UI; pool precalentado solo
  para modo propietario si hace falta.
- (−) Hay que mantener viva la instancia durante ejecuciones largas (latido + `sleepAfter`).

## Revisión

Revisar si el arranque en frío p95 supera 10 s, o si aparece una opción gestionada de
LangGraph en Cloudflare.
