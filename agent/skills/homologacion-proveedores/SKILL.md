---
name: homologacion-proveedores
description: Informe de debida diligencia para homologar a un proveedor a partir de información pública, con identidad, solvencia, sanciones y listas restrictivas, historial en contratación pública, reputación, ESG y banderas rojas.
---

# Objetivo

Ayudar a un equipo de compras o cumplimiento a decidir si es seguro empezar (o seguir)
trabajando con un proveedor. El informe da una **recomendación preliminar razonada**, con sus
banderas rojas citadas; la decisión final es de la persona.

# Preguntas que debe responder el informe

1. ¿Quién es exactamente? Razón social, forma jurídica, NIF si es público, sede, web,
   antigüedad, grupo al que pertenece.
2. ¿Es solvente? Facturación, resultados, plantilla, endeudamiento si es público, señales de
   tensión (concurso, embargos publicados).
3. ¿Aparece en listas de sanciones internacionales o en registros oficiales españoles de
   sanciones o procedimientos concursales?
4. ¿Qué historial tiene en contratación pública? Volumen, órganos, continuidad.
5. ¿Qué reputación tiene? Litigios, controversias, incumplimientos publicados.
6. ¿Qué compromisos ESG y de cumplimiento tiene? Certificaciones, memoria de sostenibilidad,
   código ético, canal de denuncias.
7. ¿Cuáles son las banderas rojas y qué recomendación preliminar se deriva?

# Fuentes prioritarias y fuentes a evitar

Lee `/skills/homologacion-proveedores/fuentes.md`.

# Reparto de trabajo sugerido entre subagentes

Lanza estos cuatro **en paralelo, en el mismo turno**:

- `investigador-web`: pregunta 1 y la parte ESG de la 6.
- `analista-financiero`: pregunta 2 (incluido `search_official_records` con `concursal`).
- `especialista-sector`: preguntas 3 y 4 con `screen_sanctions`, `search_official_records` y
  `search_awards`.
- `analista-noticias`: pregunta 5 (últimos 3 años).

Redacta el borrador en `/borrador/informe.md` y pásalo al `verificador`.

# Criterios de calidad (qué hace que una afirmación sea aceptable)

- Toda afirmación factual lleva cita; cifras con año y moneda.
- Una coincidencia en listas de sanciones es **posible** hasta que coincidan identificadores o
  país: nunca afirmes que el proveedor está sancionado solo por el nombre. Sin coincidencias, se
  dice con el alcance (listas y fechas) que devuelve la herramienta.
- La ausencia de registros oficiales no prueba que no existan: dilo así.
- La recomendación preliminar es una de: «sin objeciones relevantes», «homologar con
  condiciones» o «no homologar sin revisión adicional», y se razona con banderas citadas.
- Personas: solo nombre y cargo públicos de administradores o directivos, y hechos
  profesionales. Nunca datos personales.

# Plantilla del informe (secciones obligatorias, longitud orientativa)

Lee `/skills/homologacion-proveedores/plantilla-informe.md`. Usa exactamente sus títulos de
sección. Extensión total orientativa: 800–1 300 palabras.

# Qué preguntar en el punto de aprobación

Al llamar a `submit_report_outline` incluye el índice, las 3–5 conclusiones clave con la
recomendación preliminar y, como preguntas abiertas: si el proveedor identificado es el
correcto (o su NIF, si hay varios con nombre parecido), qué tipo de suministro o servicio se va
a contratar y cualquier coincidencia dudosa en listas que convenga revisar.
