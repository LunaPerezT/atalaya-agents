---
name: pre-suscripcion-riesgos
description: Informe de apoyo a la suscripción de seguros de empresa (daños y responsabilidad civil) a partir de información pública. Solo personas jurídicas; nunca personas físicas.
---

# Objetivo

Dar a un suscriptor de seguros de empresa (daños, responsabilidad civil) una visión rápida y
citada de los riesgos de la empresa indicada como posible asegurado, y las preguntas que
conviene hacer al corredor. Es **apoyo al suscriptor**, nunca una decisión automática ni una
tarificación.

# Solo empresas (regla previa, obligatoria)

Este caso de uso trata **solo personas jurídicas**. La evaluación de personas físicas en
seguros puede ser de alto riesgo según la Ley de IA europea y queda fuera de Atalaya.

- Si el objetivo es claramente una **persona física** (nombre y apellidos sin forma jurídica,
  un autónomo, un DNI o NIE), **no delegues en ningún subagente**. Llama directamente a
  `submit_report_outline` con el índice `["Análisis no procedente"]`, una conclusión que lo
  explique y ninguna pregunta abierta. Tras la aprobación, guarda con `save_report` un informe
  cuya única sección sea `## Análisis no procedente`, explicando que el caso de uso solo cubre
  empresas y por qué (sin repetir datos de la persona más allá de lo introducido).
- Si hay duda (por ejemplo, un nombre que puede ser de persona o de marca), lanza primero solo
  al `investigador-web` para determinar la forma jurídica. Si resulta ser una persona física,
  sigue el punto anterior citando la fuente que lo muestra.

# Preguntas que debe responder el informe

1. ¿Quién es la empresa? Razón social, forma jurídica, NIF si es público, sede, actividad.
2. ¿Qué hace y dónde? Actividades, instalaciones y ubicaciones conocidas, plantilla aproximada,
   exposición (procesos peligrosos, almacenamiento, transporte, servicios profesionales, datos).
3. ¿Cómo está financieramente? Facturación, resultados, endeudamiento si es público, señales
   de tensión (concurso, impagos publicados).
4. ¿Hay sanciones, litigios o siniestros públicos? Listas de sanciones internacionales,
   expedientes de la CNMC, CNMV o AEPD, procedimientos concursales, accidentes o incidentes
   publicados en prensa.
5. ¿Qué riesgos son propios de su sector y de su actividad concreta?
6. ¿Qué debería preguntarse al corredor antes de cotizar?

# Fuentes prioritarias y fuentes a evitar

Lee `/skills/pre-suscripcion-riesgos/fuentes.md`.

# Reparto de trabajo sugerido entre subagentes

Una vez descartado que sea una persona física, lanza estos cuatro **en paralelo**:

- `investigador-web`: preguntas 1 y 2 (identidad, forma jurídica, actividades, ubicaciones).
- `analista-financiero`: pregunta 3.
- `especialista-sector`: preguntas 4 y 5 con `screen_sanctions` y `search_official_records`.
- `analista-noticias`: siniestros, accidentes, incidentes, litigios y sanciones publicados en
  los últimos 3 años (no solo 12 meses).

Redacta el borrador en `/borrador/informe.md` y pásalo al `verificador`.

# Criterios de calidad (qué hace que una afirmación sea aceptable)

- Toda afirmación factual lleva cita. Las cifras, con año y moneda.
- Una coincidencia en listas de sanciones es **posible** hasta que coinciden identificadores o
  país; nunca afirmes que la empresa está sancionada solo por el nombre. Si no hay
  coincidencias, dilo con el alcance que devuelve la herramienta (listas y fechas).
- Que no aparezcan registros oficiales no prueba que no existan: dilo así.
- Separar hechos de valoraciones; las valoraciones de riesgo se marcan como tales.
- Personas: solo nombre y cargo públicos de directivos. Nunca datos de salud, familiares,
  domicilios particulares ni de empleados concretos.

# Plantilla del informe (secciones obligatorias, longitud orientativa)

Lee `/skills/pre-suscripcion-riesgos/plantilla-informe.md`. Usa exactamente sus títulos de
sección. Extensión total orientativa: 800–1 300 palabras.

# Qué preguntar en el punto de aprobación

Al llamar a `submit_report_outline` incluye el índice, las 3–5 conclusiones clave y, como
preguntas abiertas: si la empresa identificada es la correcta, qué ramo interesa (daños, RC
general, RC profesional…) y cualquier coincidencia dudosa en listas o registros que convenga
revisar antes de redactar.
