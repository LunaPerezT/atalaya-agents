---
name: inteligencia-comercial
description: Ficha de cuenta para preparar una reunión comercial con una empresa a partir de información pública, con cifras, noticias, prioridades, riesgos, ganchos de conversación y preguntas sugeridas.
---

# Objetivo

Preparar a una persona de ventas, preventa o gestión de cuentas para una primera reunión con
la empresa indicada. Tiene cinco minutos para leer la ficha: lo importante va primero, cada
afirmación lleva su fuente y lo que no se sabe se dice.

# Preguntas que debe responder el informe

1. ¿Quién es la empresa exactamente? Razón social, web oficial, sede, sector, tamaño aproximado.
2. ¿Cómo gana dinero? Líneas de negocio, productos o servicios principales, clientes tipo,
   mercados.
3. ¿Qué cifras públicas tiene? Facturación, empleados, resultados, financiación o cotización,
   siempre con año y fuente.
4. ¿Qué ha pasado en los últimos 12 meses? Hitos, lanzamientos, alianzas, adquisiciones,
   cambios de dirección, controversias.
5. ¿Qué prioridades parece tener ahora? Deducidas de lo anterior y marcadas como inferencia.
6. ¿Qué riesgos o señales de alerta hay? Financieros, reputacionales, regulatorios.
7. ¿De qué conviene hablar y qué conviene preguntar en la reunión?

# Fuentes prioritarias y fuentes a evitar

Lee `/skills/inteligencia-comercial/fuentes.md`.

# Reparto de trabajo sugerido entre subagentes

Lanza estos cuatro **en paralelo, en el mismo turno** (varias llamadas a `task` a la vez):

- `investigador-web`: preguntas 1 y 2. Debe identificar sin ambigüedad la empresa (si hay
  varias con el mismo nombre, elegir la más probable según el país o la web indicada y decirlo).
- `analista-financiero`: pregunta 3 y señales concursales o de mercado de valores en webs
  oficiales (apoya la pregunta 6).
- `analista-noticias`: pregunta 4 (últimos 12 meses).
- `especialista-sector`: competidores, contexto del sector y tendencias que afecten a la
  empresa (apoya las preguntas 5 y 6).

En la descripción de cada tarea incluye el nombre de la empresa, la web o el país si los
conoces y lo que esperas recibir. Cuando terminen, lee sus notas.

# Ronda de lagunas

Antes de redactar, compara las notas con las preguntas 1 a 4. Si falta un dato importante o dos
notas se contradicen en algo que cambie la ficha, lanza **un solo** encargo adicional al subagente
adecuado. Di exactamente qué falta, qué ya se ha probado, que es una ronda de lagunas y que
guarde en `/notas/<subagente>-lagunas.md`. Si no hay una laguna importante, no lo lances.

Redacta el borrador en `/borrador/informe.md` y pásalo al `verificador`.

Si el verificador deja sin respaldo un dato central de las preguntas 1 a 4 y aún tienes
presupuesto de `task`, puedes lanzar otro encargo concreto para ese dato y pedir al `verificador`
que contraste solo lo nuevo. Lo que no se pueda verificar se quita o se explica en "Confianza y
lagunas". Si recibes un aviso de límite, no delegues más.

# Criterios de calidad (qué hace que una afirmación sea aceptable)

- Toda afirmación factual lleva al menos una cita `[Sxxxxxxxx]` de una fuente registrada.
- Cifras: con año o fecha y moneda; si dos fuentes discrepan, se dicen ambas.
- Inferencias (prioridades, ganchos) marcadas como tales ("probablemente", "parece").
- Nada inventado: si no se encuentra un dato, se escribe "No encontrado en fuentes públicas".
- Personas: solo nombre, cargo y hechos profesionales públicos. Nunca datos personales
  (domicilios, familia, salud, opiniones políticas o religiosas).
- Lo que el verificador marque como "sin respaldo" se elimina; lo "débil" o "contradictorio"
  se matiza o se explica en "Confianza y lagunas".

# Plantilla del informe (secciones obligatorias, longitud orientativa)

Lee `/skills/inteligencia-comercial/plantilla-informe.md`. Usa exactamente sus títulos de
sección. Extensión total orientativa: 700–1 200 palabras.

# Qué preguntar en el punto de aprobación

Al llamar a `submit_report_outline` incluye:
- El índice con lo que dirá cada sección en una línea.
- Las 3–5 conclusiones clave.
- Como preguntas abiertas: si la empresa identificada es la correcta (cuando haya duda),
  si la persona quiere poner el foco en algún producto, área o interlocutor, y cualquier
  dato contradictorio que convenga decidir antes de redactar.
