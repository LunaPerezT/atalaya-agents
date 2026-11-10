# ADR-009 · Producción sin coste: agente en Render, `workers.dev` y CAPTCHA de prueba

- **Estado**: aceptada (provisional, hasta contratar Workers Paid y un dominio). **Sustituida en la
  parte del agente por [ADR-012](ADR-012-agente-produccion-cloud-run.md)** (2026-11-10): el agente de
  producción va en Cloud Run, no en Render. Lo demás (`workers.dev`, CAPTCHA de prueba, Access solo
  en `/admin`, invitados apagados por defecto y la confirmación escrita de SEC-71) sigue vigente.
- **Fecha**: 2026-11-03
- **Amplía**: ADR-008 (que solo cubría staging)

## Contexto

La fase 10 despliega producción. El diseño (ADR-001, ADR-007, `docs/07` §1) supone Cloudflare
Containers (plan Workers Paid), un dominio propio con `custom_domain` y el widget real de
Turnstile. La propietaria decidió el 2026-11-03 no pagar todavía ni el plan ni un dominio. Tres
consecuencias:

1. El agente no puede correr en Containers: se reutiliza el adaptador de Render de ADR-008.
2. Sin dominio, producción vive en `https://atalaya-gateway.<subdominio>.workers.dev`.
3. El panel de Turnstile no admite hostnames `*.workers.dev` (comprobado en la fase 09): no hay
   widget real. El CAPTCHA de Supabase en producción usa la pareja de claves de **prueba** de
   Cloudflare, que siempre valida.

Se valoró poner Access delante de toda la producción (como staging) para compensar el CAPTCHA
inútil; la propietaria eligió mantener el diseño original de Access **solo en `/admin*` y
`/api/admin*`** para que clientes e invitados entren sin un paso de Zero Trust.

## Decisión

- **Agente**: dos servicios web gratuitos de Render nuevos, `atalaya-agent-owner-prod` y
  `atalaya-agent-guest-prod` (Frankfurt), definidos en `render.production.yaml` (Blueprint propio,
  *Blueprint Path* en el panel). Mismo esquema que staging: el de invitado sin ninguna clave del
  propietario, un secreto de token interno por servicio, y ninguno compartido con staging.
- **Despliegue del agente con aprobación (SEC-71)**: `autoDeployTrigger: off` en los dos
  servicios; `deploy-production.yml` los despliega, tras la aprobación del entorno `production`,
  con sus *deploy hooks* (secretos `RENDER_DEPLOY_HOOK_OWNER` / `_GUEST`) y `ref=<sha>`, de modo
  que Worker y agente salen del mismo commit.
- **Worker**: `env.production` con `AGENT_BACKEND=render`, `workers_dev: true`,
  `preview_urls: false`, sin `routes` ni `containers`.
- **Access**: una aplicación *self-hosted* de Zero Trust con dos destinos,
  `<host>/admin` y `<host>/api/admin` (con sus subrutas), política *Allow* con solo los correos de
  administración. El Worker sigue exigiendo el JWT de Access en `/api/admin/*` (falla cerrado).
- **CAPTCHA**: Supabase de producción con el secreto de prueba
  `1x0000000000000000000000000000000AA` y la SPA con la clave de sitio de prueba
  `1x00000000000000000000AA`.
- **Modo invitado apagado por defecto en producción**: el KV `FLAGS` de producción se crea con
  `{"guest_mode": false, "runs_enabled": true, "maintenance": false}` y la segunda barrera
  `private.app_settings.guest_enabled = false`. Se enciende desde `/admin` solo durante una demo o
  una prueba y se apaga al terminar (runbook `docs/demo/checklist-previa.md`).

## Riesgos aceptados (solo mientras dure este ADR)

| Control | Diseño | Con este ADR | Mitigación y riesgo residual |
|---|---|---|---|
| SEC-10 fuerza bruta en login | Turnstile + límites | Sin CAPTCHA efectivo | `RL_LOGIN` 5/min/IP, 10/h por correo (Durable Object), límites de Supabase Auth, contraseñas ≥ 12 y filtradas rechazadas, MFA obligatorio para admins, registro cerrado (solo cuentas que crea el admin). Residual: ataques distribuidos lentos contra cuentas de clientes temporales (caducan a los 7 días) |
| SEC-17 abuso del modo invitado | CAPTCHA en el inicio anónimo | Sin CAPTCHA | Invitados apagados por defecto (dos barreras); 3 sesiones/h por IP; 5 ejecuciones/24 h por sesión; purga a las 24 h. Las ejecuciones de invitado gastan las claves del invitado, no las del propietario |
| SEC-28 comprobador de claves robadas | CAPTCHA antes de probar claves | El CAPTCHA no frena bots | Mismo interruptor apagado por defecto; 3 intentos/h por IP. Residual: con el modo encendido, un bot puede validar ~3 claves/h por IP |
| SEC-27 sin ingreso público al agente | Solo binding del DO | URL pública `*.onrender.com` | Token interno HS256 de 60 s, secreto distinto por servicio y por entorno; `/healthz` sin datos |
| SEC-60 egress con lista blanca | `allowedHosts` + `interceptHttps` | Salida libre | ADR-007: sin ejecución de código, hosts fijos en código, `validate_public_url`; red teaming `rt-20`…`rt-24` |
| Un contenedor por ejecución | Sí | Una instancia por servicio | `ATALAYA_MAX_CONCURRENT_RUNS=1`; bóveda vaciada al terminar cada ejecución |
| SEC-71 despliegue no autorizado | Revisora obligatoria en el entorno `production` y `main` protegida | GitHub Free no ofrece revisores de entorno ni protección de ramas en repositorios privados (comprobado el 2026-11-03) | `deploy-production.yml` solo manual, con confirmación escrita `desplegar-produccion`, desde `main` o `v*` en `main` con CI verde; el entorno solo admite esas referencias; las etiquetas no despliegan; Render sin autodespliegue; la propietaria es la única colaboradora con escritura. Residual: una cuenta de GitHub comprometida despliega sin segundo control (MFA en GitHub, SEC-62) |
| Disponibilidad | Arranque ~3 s | Despertar 32–42 s tras 15 min sin tráfico; **750 h de instancia gratis al mes por *workspace* de Render**, compartidas con staging; al agotarlas Render suspende **todos** los servicios gratuitos hasta el mes siguiente | Despertar los servicios antes de la demo (checklist); repeticiones como plan B; preferir un *workspace* de Render separado para producción. Residual: cualquiera puede mantener despierta la instancia llamando a `/healthz` y consumir horas |

## Consecuencias

- (+) Producción completa sin coste, con todos los controles de autorización, RLS, saneado y
  límites intactos.
- (−) Producción no es apta para un uso abierto: la checklist §7 de `docs/05` se cierra con estas
  excepciones anotadas, no sin ellas.
- (−) Cuatro servicios de Render que mantener a mano (variables en el panel).
- **Salida** (en este orden, cada paso independiente):
  1. Dominio propio → `routes` con `custom_domain`, widget real de Turnstile, retirar la pareja de
     prueba de producción (cierra SEC-10/17/28 tal como se diseñaron).
  2. Workers Paid → `AGENT_BACKEND=container` en producción, retirar `render.production.yaml`
     (cierra SEC-27/60 y la disponibilidad).
