# ADR-003 · Gestión de credenciales (propietario e invitados)

- **Estado**: aceptada
- **Fecha**: 2026-10-29

## Contexto

Dos tipos de acceso: usuarios creados por el admin, que consumen las claves del propietario,
e invitados que aportan sus propias claves (LLM, búsqueda, LangSmith opcional). Las claves son
el activo más sensible del sistema: una fuga cuesta dinero y reputación.

## Decisión

**Propietario**
- Claves de proveedores LLM en **Cloudflare AI Gateway con BYOK** (Secrets Store). El
  contenedor solo conoce el token del gateway y el alias. Límites de gasto y tasa en el
  gateway.
- Clave de búsqueda y LangSmith como secretos del Worker, inyectados como `envVars`
  **solo** en contenedores de modo propietario.

**Invitado**
- El formulario envía las claves una vez a `POST /api/guest/start`. El Worker las valida, las
  cifra con AES-256-GCM (clave maestra en secretos del Worker, AAD = `user_id` + expiración)
  y las guarda en una cookie `gk` `HttpOnly; Secure; SameSite=Strict; Path=/api; Max-Age=7200`.
- No se almacenan en base de datos, KV, logs ni trazas.
- Al lanzar una ejecución, el Worker descifra y envía las claves al contenedor en el cuerpo de
  la petición interna. El contenedor las guarda en una **bóveda en memoria** por ejecución, que
  se vacía al terminar.

**Regla transversal**: ninguna credencial entra en el estado de LangGraph, en la
configuración `configurable`, en metadatos de ejecución, en eventos ni en el prompt.

## Alternativas descartadas

- `sessionStorage` / `localStorage`: legible por cualquier XSS.
- Base de datos cifrada: añade responsabilidad de custodia sin beneficio para una demo.
- Enviar claves en cada petición desde el navegador: multiplica la exposición.

## Consecuencias

- (+) Un XSS no puede leer claves ni tokens.
- (+) Un volcado de la base de datos no contiene credenciales.
- (−) Si el invitado borra cookies, vuelve a introducir sus claves. Aceptable.
- (−) La rotación de la clave maestra invalida las sesiones de invitado activas. Aceptable.
