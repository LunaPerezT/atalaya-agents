# ADR-005 · Excepciones a la política de confianza de pnpm

- **Estado**: aceptada
- **Fecha**: 2026-10-30

## Contexto

`pnpm-workspace.yaml` activa `trustPolicy: no-downgrade` (SEC-33, SEC-73). pnpm rechaza una
versión cuyo nivel de confianza (*provenance*, *trusted publisher*) es menor que el de versiones
publicadas antes. La comparación es por **fecha de publicación**, no por semver, así que salen
falsos positivos con ramas de mantenimiento: un parche de una rama antigua publicado sin
provenance después de versiones nuevas que sí la tienen.

En la fase 01 esto bloqueó `eslint-plugin-react-hooks` 7, que depende de `semver@6.3.1`.
Sin ese plugin no hay comprobación de las reglas de los hooks (`rules-of-hooks`,
`exhaustive-deps`). Esas reglas detectan errores reales en el código más delicado de la SPA:
cierres obsoletos en `useRunStream` o en el reproductor de ejecuciones.

## Decisión

1. Se admiten excepciones en `trustPolicyExclude` solo si se cumplen **todas** estas condiciones:
   - versión **exacta** (`nombre@x.y.z`), nunca solo el nombre ni un rango;
   - dependencia **solo de desarrollo**, que no llega al bundle, al Worker ni a la imagen del
     agente;
   - el rechazo se explica por el criterio de fechas (rama de mantenimiento), no por un cambio
     de mantenedor ni por un paquete nuevo;
   - comentario junto a la entrada con el motivo, el paquete que la necesita y este ADR.
2. Las demás políticas siguen activas para ese paquete: `minimumReleaseAge`,
   `blockExoticSubdeps`, el lockfile y `pnpm audit`.
3. No se usa `trustPolicyIgnoreAfter`, que desactivaría la comprobación para cualquier paquete
   antiguo.
4. **Primera excepción**: `semver@6.3.1`, para `eslint-plugin-react-hooks`. Se aplica en el
   primer bloque de la fase 02, junto con el plugin, su configuración en `eslint.config.js` y la
   corrección de lo que detecte.
5. Las excepciones se revisan al cerrar cada fase. Si el paquete que la necesita deja de
   depender de esa versión, la excepción se elimina.

## Consecuencias

- (+) Se recuperan las reglas de hooks sin desactivar la política para todo el árbol.
- (+) Toda excepción queda visible, justificada y acotada a una versión exacta.
- (−) Si esa versión exacta se republicara de forma maliciosa, no la detectaría esta política.
  Riesgo bajo: npm no permite republicar una versión existente, y el lockfile fija la integridad
  (hash).
- (−) Mantenimiento: revisar la lista en cada cierre de fase.
