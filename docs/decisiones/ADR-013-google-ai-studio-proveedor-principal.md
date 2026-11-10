# ADR-013 · Google AI Studio (Gemini API de pago) como proveedor principal de LLM

- **Estado**: aceptada
- **Fecha**: 2026-11-10
- **Amplía**: ADR-010 (catálogo multiproveedor; Google se añadió el 2026-11-06) y ADR-003 (claves
  del propietario como BYOK en AI Gateway)

## Contexto

Atalaya elige el modelo en cada ejecución desde un catálogo (ADR-010). Con los proveedores probados
hasta ahora ocurrió esto:
- **Kimi**: no terminó informes dentro del tope de coste.
- **Groq**: el plan gratuito no basta.
- **Anthropic**: funciona (Haiku 5.5), pero el crédito se agotó a mitad del red team.

La propietaria decidió el 2026-11-10 que, **a partir de ahora, los LLM del propietario los
proporciona su clave de Google AI Studio** (Gemini API), y que se podría usar otro servicio de
Google si conviniera.

Lo que ya existía:
- **Código**: el proveedor `google`, con transporte nativo `langchain-google-genai` (conserva las
  firmas de pensamiento entre llamadas a herramientas), ruta de AI Gateway `google-ai-studio` y host
  `generativelanguage.googleapis.com`.
- **Sondas del 2026-11-06**: `gemini-3.1-flash-lite` hace el ciclo con herramientas por AI Gateway.
  `gemini-2.5-flash-lite` ya no se ofrece a usuarios nuevos (404). La primera sonda falló con 402 por
  crédito de prepago agotado: el proyecto de AI Studio funciona con **prepago**.

## Decisión

### Proveedor por defecto
**Google, con la Gemini API de pago** (proyecto de AI Studio con facturación de Cloud). Se usa para el
coordinador, los subagentes, el juez de las evaluaciones y la compactación, si se activa.

### Clave
La clave de AI Studio del propietario va **solo** como BYOK del proveedor `google-ai-studio` en AI
Gateway, igual que el resto de claves del propietario (ADR-003):
- staging y producción usan claves distintas, cada una en su gateway (`atalaya-staging` /
  `atalaya-prod`);
- el agente nunca la tiene: envía `cf-aig-authorization` y el gateway pone la clave
  (`gateway_chat_google`);
- para el arnés local de evaluaciones, la clave de desarrollo va en `GEMINI_API_KEY` dentro de
  `%USERPROFILE%\.atalaya\`, fuera del proyecto.

### Solo el nivel de pago
- Con una cuenta de facturación de Cloud activa, **todo** el uso de la Gemini API y de AI Studio se
  trata como servicio de pago a efectos de datos: Google no usa prompts ni respuestas para mejorar
  sus productos, y los registra un tiempo limitado solo para detectar abusos.
- Las condiciones obligan además a usar servicios de pago para dar servicio a usuarios del EEE.
- Por eso, ningún entorno usa una clave de un proyecto sin facturación (SEC-81).

### Modelos del catálogo
Migración `20261110100000_gemini_principal`, con los precios oficiales del 2026-11-10:

| Modelo | Uso propuesto | Precio en el catálogo (USD por millón, entrada / salida) |
|---|---|---|
| `gemini-3.8-flash` (GA, pensamiento `medium` por defecto) | coordinador | 1,50 / 7,50. Es el precio estándar desde el 1/1/2027; hasta el 31/12/2026 Google cobra 0,75 / 3,75. El tope de coste usa el más alto |
| `gemini-3.5-flash-lite` (pensamiento `minimal` por defecto) | subagentes | 0,30 / 2,50 |
| `gemini-3.1-flash-lite` (ya estaba) | alternativa barata | 0,25 / 1,50 |

- **Esfuerzo**: queda vacío (cada modelo usa su nivel de pensamiento por defecto) hasta medirlo. El
  agente pasa `effort` como `thinking_level`. De los valores que admite el catálogo, con Gemini solo
  se pueden usar `low`, `medium` y `high`.
- **Invitados**: siguen con Google **cerrado** (`guest_enabled = false`) hasta que la propietaria
  decida abrirlo.
- **Otros proveedores**: siguen en el catálogo. La propietaria los apaga o enciende desde el panel.

## Alternativa: Vertex AI (otro servicio de Google)

Vertex AI sirve los mismos modelos Gemini con las condiciones de Google Cloud, endpoints regionales
(también en la UE) y facturación en el mismo proyecto que Cloud Run. AI Gateway tiene un proveedor `google-vertex-ai` con BYOK: guarda la clave
JSON de una cuenta de servicio y elige la región.

**No se adopta todavía** porque obliga a:
1. añadir un proveedor nuevo en código (`core/providers.py`, `apps/gateway/src/lib/providers.ts` y
   el `check` de `model_catalog`) con sus hosts `*-aiplatform.googleapis.com`. Es un cambio de egress
   que exige revisión;
2. guardar como BYOK una **clave JSON de cuenta de servicio**, más delicada que una clave de API
   (credencial de larga duración de Google Cloud), o bien llamar a Vertex desde Cloud Run con la
   identidad del servicio, sin AI Gateway, perdiendo sus límites de gasto y registros;
3. volver a probar el transporte (`langchain-google-genai` admite Vertex con `vertexai=True`; falta
   la sonda).

Se adopta cuando se necesite residencia de datos en la UE garantizada por contrato o facturación
única en Google Cloud. Haría falta otra ADR para el proveedor nuevo.

## Consecuencias

- (+) Un proveedor con precios bajos y modelos con herramientas probados por AI Gateway. El coste
  estimado de un informe bajaría frente a Haiku (sin medir: hay que repetir `empresas-demo` con
  Gemini antes de afirmarlo).
- (+) Sin datos para entrenamiento, por el nivel de pago.
- (−) Prepago: si se agota el crédito, Google responde 402 `RESOURCE_EXHAUSTED` y la ejecución falla
  como `provider_error`. Hay que vigilar el saldo de AI Studio, igual que el de AI Gateway (checklist
  previa).
- (−) El precio de `gemini-3.8-flash` se duplica el 1/1/2027. El catálogo ya usa el precio estándar
  para el tope; hay que revisar el coste real en enero.
- (−) Google retira modelos con poco aviso (2.5 Flash-Lite cerrado a usuarios nuevos). Hay que
  revisar el catálogo cada mes con la página de modelos.
- Falta medir: calidad, tiempo y coste por informe con Gemini (encargo C del HANDOFF). Los modelos
  propuestos por rol son una hipótesis hasta entonces.
