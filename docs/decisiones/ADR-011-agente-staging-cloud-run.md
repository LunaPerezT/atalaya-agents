# ADR-011 · Agente de staging en Cloud Run

- **Estado**: aceptada
- **Fecha**: 2026-11-05
- **Sustituye en parte a**: ADR-008, solo para el servicio de propietario de staging
- **Ampliada por**: [ADR-012](ADR-012-agente-produccion-cloud-run.md) (producción en Cloud Run, con
  Secret Manager y despliegue federado desde `deploy-production.yml`)

## Contexto

En Render gratis el agente tiene 0,15 de CPU y la agota durante los análisis: leer una nota virtual
tarda unos 10 segundos. Además se reinició dos veces sin despliegue ni fallo registrado, cada push
lo redespliega y mata la ejecución en curso, y se apaga 15 minutos después de la última petición.

## Decisión

El servicio de propietario de staging pasa a **Google Cloud Run**, con la misma imagen: 1 vCPU, 1 GiB,
CPU siempre asignada, entre 0 y 1 instancias y 60 minutos por petición. El Worker sigue usando el
adaptador HTTPS de ADR-008: solo cambia `AGENT_OWNER_URL`. El servicio de invitado sigue en Render.

- **Una sola instancia**: las ejecuciones viven en memoria, y el flujo y la reanudación deben llegar
  a la misma.
- **CPU siempre asignada**: el agente trabaja en segundo plano, fuera de las peticiones.
- **Despliegue manual** con `scripts/desplegar-cloud-run.ps1`: un push ya no reinicia el agente.
- **`/health`**: Cloud Run reserva algunas rutas terminadas en `z`, así que `/healthz` no sirve desde
  fuera. Se mantiene para Render y para el `HEALTHCHECK` de la imagen.
- **`ATALAYA_PUBLIC_URL`**: la dirección con la que el agente se llama a sí mismo durante un análisis.

## Consecuencias

- (+) Unas 6 veces más CPU y sin apagados durante una ejecución, según la configuración elegida.
- (+) Volver a Render es cambiar `AGENT_OWNER_URL`.
- (−) Pide cuenta de facturación con tarjeta: fijar una alerta de presupuesto. El nivel gratuito
  consultado el 2026-11-05 da 240.000 vCPU-segundos y 450.000 GiB-segundos al mes con esta facturación.
- (−) Las variables están en la configuración del servicio, como en Render. Pasarlas a Secret Manager
  queda pendiente.
- (−) El código del agente ya no se despliega solo: tras cambiarlo hay que ejecutar el script.
- SEC-27 no cambia: URL pública protegida por el token interno de 60 s, igual que en ADR-008.
