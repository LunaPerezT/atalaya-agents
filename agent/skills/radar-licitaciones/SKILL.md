---
name: radar-licitaciones
description: Contratos públicos españoles abiertos hoy a los que podría presentarse una empresa, con análisis ir/no ir y un esquema de memoria técnica para la mejor oportunidad, a partir de la Plataforma de Contratación del Sector Público e información pública.
---

# Objetivo

Decirle a un equipo de bid management o de dirección comercial a qué licitaciones públicas
**abiertas a fecha de hoy** podría presentarse la empresa, cuáles merecen el esfuerzo y cómo
empezar la mejor oferta. El dato que manda es la Plataforma de Contratación del Sector Público
(servidor MCP `placsp`): toda licitación propuesta sale de ahí, con su enlace oficial.

# Preguntas que debe responder el informe

1. ¿Qué hace la empresa y qué capacidades acredita (actividad, tamaño, sectores, regiones,
   certificaciones o clasificaciones públicas)?
2. ¿Qué historial tiene en contratación pública? Órganos que la contratan, tipos de contrato
   (CPV), importes, competencia en esas adjudicaciones.
3. ¿Qué licitaciones están **en plazo hoy** y encajan con su actividad? Para cada una: objeto,
   órgano, presupuesto sin IVA, fin de plazo, días restantes y enlace oficial.
4. Para cada licitación propuesta: ¿ir o no ir, y por qué?
5. Para la mejor: ¿cómo debería estructurarse la memoria técnica según sus criterios de
   adjudicación?

# Fuentes prioritarias y fuentes a evitar

Lee `/skills/radar-licitaciones/fuentes.md`.

# Reparto de trabajo sugerido entre subagentes

Lanza estos cuatro **en paralelo, en el mismo turno**:

- `especialista-sector`: preguntas 2 a 4 con las herramientas MCP de licitaciones (es el
  trabajo central). Pásale el nombre de la empresa, la web o el país si los conoces y lo que ya
  sepas de su actividad.
- `investigador-web`: pregunta 1 (identidad, actividad, capacidades, regiones donde opera).
- `analista-financiero`: tamaño y solvencia aproximada (facturación, empleados), que
  condicionan qué importes son realistas.
- `analista-noticias`: últimos 12 meses (contratos ganados, alianzas, expansión geográfica).

Con sus notas, elige como máximo **5 licitaciones**, redacta el borrador en
`/borrador/informe.md` (incluido el esquema de memoria técnica de la mejor, construido a partir
de los criterios de adjudicación que devuelve `get_tender`) y pásalo al `verificador`.

# Criterios de calidad (qué hace que una afirmación sea aceptable)

- **Solo licitaciones en plazo**: el fin de plazo es posterior a la fecha de hoy y cada una
  lleva la cita del campo `cita` de la respuesta de `placsp`. Nunca propongas una licitación que
  no haya devuelto `search_open_tenders` o `get_tender`.
- Importes sin IVA y con su moneda; plazos con fecha y hora tal como figuran.
- El encaje se justifica con hechos citados (actividad, CPV del historial, región, tamaño),
  y el ir/no ir menciona riesgos concretos: plazo corto, importe fuera de escala, solvencia,
  competencia alta o requisitos que no constan.
- El esquema de memoria técnica sigue los criterios de adjudicación y sus pesos tal como los
  devuelve `get_tender`; lo que sea propuesta propia se marca como sugerencia.
- Si no hay licitaciones abiertas con encaje, se dice y se explica qué se buscó (CPV, región).
- Personas: solo nombre y cargo públicos. El historial de adjudicaciones nunca incluye
  personas físicas.

# Plantilla del informe (secciones obligatorias, longitud orientativa)

Lee `/skills/radar-licitaciones/plantilla-informe.md`. Usa exactamente sus títulos de sección.
Extensión total orientativa: 900–1 500 palabras.

# Qué preguntar en el punto de aprobación

Al llamar a `submit_report_outline` incluye:
- El índice y, en las conclusiones clave, las licitaciones propuestas (título corto, importe,
  días restantes) y cuál recomiendas para la memoria técnica.
- Como preguntas abiertas: si la persona quiere priorizar otra licitación para la memoria,
  limitar por región o importe, o descartar alguna.
