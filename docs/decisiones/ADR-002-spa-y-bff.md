# ADR-002 · SPA React + Worker BFF en el mismo origen

- **Estado**: aceptada
- **Fecha**: 2026-10-29

## Contexto

La interfaz es una aplicación autenticada y muy interactiva (streaming de eventos, paneles,
árbol de agentes). No necesita SEO ni renderizado en servidor. Se despliega en Cloudflare.

Opciones: Next.js en Workers (Cloudflare recomienda ahora vinext para apps nuevas; OpenNext
como alternativa) o SPA con Vite servida como Static Assets por el mismo Worker que la API.

## Decisión

SPA React 19 + Vite, servida por el **mismo Worker** que actúa de API/BFF (Hono). La SPA
nunca habla con Supabase directamente.

## Consecuencias

- (+) Un solo origen: sin CORS, cookies `HttpOnly; SameSite=Strict`, CSP sencilla y estricta.
- (+) Menos superficie de ataque (sin server actions, sin SSR, sin caché de páginas con datos
  de usuario).
- (+) Tokens fuera del alcance de JavaScript (mitiga robo de sesión por XSS).
- (−) Sin SSR: la primera carga muestra un esqueleto. Irrelevante para una app tras login.
- (−) Toda lectura de datos pasa por el Worker (más código de API). Aceptable: es justo
  donde queremos aplicar autorización y límites.
