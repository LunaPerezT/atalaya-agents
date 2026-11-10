# ADR-006 · Rol y estado de la cuenta en el JWT y registro cerrado mediante hooks de Auth

- **Estado**: aceptada
- **Fecha**: 2026-10-31

## Contexto

El Worker y la RLS de Postgres leen el rol del JWT (`app_metadata.role`); nunca de
`user_metadata`, que el usuario puede editar (SEC-13). `public.profiles` replica el rol para
consultas y guarda además el estado (`active`/`disabled`) y la caducidad de las cuentas de demo
(SEC-16). Hacía falta decidir cómo llega el rol al JWT y quién manda si ambos difieren.

## Decisión

- **`public.profiles` es la única fuente de verdad** de rol, estado y caducidad. Nadie la escribe
  por la Data API (sin grants ni políticas de escritura); el Worker de administración la cambia
  con la clave secreta y deja rastro en `audit_log`.
- El **alta** pasa por la API de administración con `app_metadata = {role, expires_at,
  created_by}` (solo la clave secreta puede fijarlo). Un trigger sobre `auth.users`
  (`private.handle_new_user`) crea el perfil a partir de ese `app_metadata`; los usuarios
  anónimos no tienen perfil.
- Un ***custom access token hook*** (`private.custom_access_token_hook`, configurado en
  `[auth.hook.custom_access_token]`) se ejecuta antes de emitir **cada** token (inicio de sesión,
  refresco, anónimo):
  - copia `profiles.role` en `app_metadata.role`, pisando cualquier valor previo;
  - **deniega el token** (HTTP 403, `account_inactive`) si la cuenta está desactivada, caducada
    o no tiene perfil;
  - a los invitados les quita cualquier `role` de `app_metadata`.
- Un segundo hook, ***before user created*** (`private.before_user_created_hook`), cierra el
  registro público: solo deja crear usuarios anónimos o con `app_metadata.role` `admin`/`member`,
  que la API pública no puede fijar (solo la de administración, con la clave secreta). El resto
  recibe 403 `signup_disabled`. Hace falta porque GoTrue trata el inicio anónimo como un registro:
  con `enable_signup = false` no habría invitados, y `[auth.email] enable_signup = false`
  desactiva también el inicio de sesión con correo (añadido el 2026-10-31 tras el E2E).
- Los hooks no son `security definer`: corren como `supabase_auth_admin`, que tiene `execute`
  sobre ellos, `select` sobre `profiles` y una política RLS propia. `authenticated`, `anon` y
  `public` no pueden ejecutarlos, y el esquema `private` no se expone por la Data API.

## Alternativas descartadas

- **El admin escribe `app_metadata.role` y `profiles.role` a la vez** (procedimiento de admin):
  dos fuentes de verdad que pueden divergir, y desactivar o caducar una cuenta no afecta a los
  tokens ya emitidos hasta que el Worker lo compruebe en cada petición. Más simple, pero solo
  frena en `start_run` y en el Worker.
- **Leer `profiles` en cada política RLS** en vez del JWT: una consulta por fila evaluada y la
  misma información en dos sitios; el JWT ya va firmado y el Worker lo verifica con JWKS.

## Consecuencias

- Cambiar el rol o desactivar una cuenta surte efecto en el **siguiente refresco** (como mucho
  `jwt_expiry` = 900 s). Para un corte inmediato, el Worker además cierra las sesiones del
  usuario con la API de administración (fase 05).
- Si el hook falla (perfil inexistente, error de permisos), **nadie puede iniciar sesión**: es un
  fallo cerrado. Cualquier cambio en `profiles` o en el hook debe pasar `scripts/probar-hook-auth.ps1`.
- Las pruebas pgTAP ejercen la lógica del hook como función; los permisos reales de
  `supabase_auth_admin` (que `postgres` no puede asumir en local) se comprueban de punta a punta
  contra GoTrue con `scripts/probar-hook-auth.ps1`.
- En los proyectos remotos, los dos hooks se activan también en el panel (Authentication → Hooks)
  o con `supabase config push`. **Si el hook `before_user_created` no está activo, el registro
  público queda abierto** (`enable_signup = true`): está en el checklist de `docs/05` §7.
