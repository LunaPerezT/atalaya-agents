# ADR-010 · Modelos de varios proveedores, elegidos al lanzar cada informe

- **Estado**: aceptada
- **Fecha**: 2026-11-04
- **Amplía**: ADR-003 (claves y BYOK), ADR-007 (egress)

## Contexto

Atalaya solo usaba Moonshot, por una única ruta de AI Gateway fijada por configuración. Las
mediciones de staging (`wiki/aprendizajes/tiempo-ejecucion-agente.md`) y la comparativa de modelos
mostraron que conviene poder cambiar de modelo sin desplegar y por ejecución, y que el coste entre
modelos varía unas 40 veces. La propietaria pidió elegir modelos de Groq, Anthropic, OpenAI,
Moonshot y DeepSeek al lanzar cada informe, en modo invitado y propietario, con permisos por
usuaria desde el panel de admin y mostrando después los modelos usados.

## Decisión

1. **Catálogo en base de datos** (`public.model_catalog`): modelos, precios, esfuerzo y aviso se
   editan desde el panel. Sin acceso directo para los roles de la API: las lecturas pasan por
   `model_options()` (sin precios) y `launch_run()`.
2. **Proveedores fijos en código** (`core/providers.py`, `apps/gateway/src/lib/providers.ts` y el
   `check` de la tabla). Un proveedor nuevo amplía la lista de hosts, así que exige revisión.
3. **Autorización en el servidor**: `launch_run` comprueba modelo activo y permiso dentro de la
   misma transacción que `start_run`. El Worker comprueba además que un invitado tenga clave de ese
   proveedor. Rechazado, no queda ejecución creada.
4. **Foto en la ejecución**: `runs.model_config` y `runtime_state.models` guardan proveedor,
   modelo, nombre, precios y esfuerzo. Editar el catálogo no cambia informes ni reanudaciones.
5. **Precio obligatorio**: un modelo sin precio desactivaría el tope de coste (SEC-37).
6. **Transporte por proveedor**: vía Anthropic para Moonshot, Anthropic y DeepSeek; vía OpenAI para
   Groq y OpenAI. `langchain-openai` ya era dependencia. En modo propietario el `Authorization` se
   retira en un gancho del cliente HTTP, porque `langchain-openai` solo admite cabeceras de texto.
7. **`ATALAYA_AI_GATEWAY_BASE_URL` no cambia**: el agente deduce la raíz del gateway quitando la
   ruta antigua de Moonshot.
8. **Egress de invitado**: solo los hosts de los proveedores con clave en esa ejecución.

## Alternativas descartadas

- **Lista fija en código**: obliga a desplegar por cada cambio de precio o modelo.
- **Proveedores desde el panel**: permitiría abrir egress hacia cualquier host.
- **OpenRouter como puerta única**: añade un encargado más y no cubre BYOK con AI Gateway.

## Consecuencias

- `POST /api/runs` exige `models`; el formulario de invitado admite varias claves.
- `Settings.allowed_models` y `GUEST_MODELS` desaparecen. La CLI y las evaluaciones siguen usando
  `ATALAYA_COORDINATOR_MODEL` y `ATALAYA_WORKER_MODEL`.
- `ATALAYA_LLM_RPM` solo limita Moonshot: en los demás proveedores el 429 lo gestiona
  `ModelRetryMiddleware`.
- La compactación con modelo barato sigue yendo por `ATALAYA_SUMMARY_BASE_URL`, en vía Anthropic.
- Groq, OpenAI, Anthropic y DeepSeek entran en el inventario de encargados (SEC-81), con la
  revisión de retención pendiente. DeepSeek queda desactivado hasta hacerla.

## Ampliación 2026-11-06: Google (Gemini)

Se añade **Google** como sexto proveedor fijo en código (migración
`20261106100000_proveedor_google`, que amplía el `check` de `model_catalog`), con transporte propio
`google` y salida por AI Gateway en modo propietario. Las sondas con herramientas de
`gemini-2.5-flash-lite`, `gemini-3.1-flash-lite` y `gemini-3.1` salen bien
(`cli.probe_llm --pasarela`, 2026-11-06). Como cualquier proveedor nuevo, amplía la lista de hosts de
salida del invitado y entra en el inventario de encargados (SEC-81).

## Sin comprobar

A 2026-11-10: Anthropic (Claude Haiku 5.5) sí tiene ejecuciones reales completas en staging y en el
arnés de evaluación. Groq, OpenAI y DeepSeek siguen sin ninguna ejecución real con deepagents. Google
solo tiene sondas, sin un análisis completo. Las pruebas cubren rutas, cabeceras y permisos, no el
comportamiento de cada modelo.
