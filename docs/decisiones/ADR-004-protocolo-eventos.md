# ADR-004 · Protocolo de eventos propio y persistido

- **Estado**: aceptada
- **Fecha**: 2026-10-29

## Contexto

La interfaz necesita dos vistas sobre la misma ejecución, reconexión tras desconexión,
repetición de ejecuciones grabadas para demos y garantías de que ningún secreto llega al
navegador. LangChain ofrece `useStream` (React), con soporte de subagentes y transportes
personalizados, que espera el protocolo del Agent Server.

## Decisión

El servicio de agente normaliza el stream de LangGraph (modos `messages`, `updates` y
`custom`, con subgrafos) a un **protocolo de eventos Atalaya** con esquema JSON versionado en
`packages/events`. Cada evento se redacta, se numera (`seq`), se persiste en `run_events` y se
emite por SSE. La SPA consume este protocolo con un hook propio (`useRunStream`).

`useStream` de `@langchain/react` queda como alternativa documentada si en el futuro se
adopta el Agent Server.

## Consecuencias

- (+) Un único punto de redacción y validación antes de que nada salga del contenedor.
- (+) Reconexión y repetición triviales (leer `run_events` desde `seq`).
- (+) Independencia de cambios en el protocolo interno de LangGraph: solo cambia el normalizador.
- (−) Mantener el normalizador cuando cambie la API de streaming de deepagents (cubierto por
  tests con streams grabados).
