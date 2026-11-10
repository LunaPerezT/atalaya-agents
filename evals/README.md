# Evaluaciones (fase 08)

Diseño y umbrales en `docs/06-evaluaciones-observabilidad.md`. El código de evaluación vive en el
paquete del agente (`services/agent/src/atalaya_agent/evaluation/`), con sus tests, ruff y mypy;
aquí quedan los datos y los comandos. Todo se ejecuta **desde la raíz del repo**:

```bash
uv run --project services/agent python -m evals.<comando> …
```

## Contenido

| Ruta | Qué es |
|---|---|
| `datasets/empresas-demo.jsonl` | 24 empresas (10 IBEX, 7 medianas, 4 startups, 3 sector público) repartidas entre las 4 skills; `smoke` = 5 (una o más por skill) |
| `datasets/casos-limite.jsonl` | 12 casos: homónimas, sin información (ficticias), entradas mal formadas, otros idiomas, disueltas, persona física |
| `hojas/empresas-demo.csv` | Hoja de verificación para Excel (`;`): la rellena la propietaria |
| `cassettes/<dataset>/<id>.json` | Respuestas grabadas de búsqueda, extracción y MCP (se crean con `--cassette record`) |
| `baselines/<dataset>-<subset>.json` | Línea base para detectar regresiones (`--guardar-linea-base`) |
| `resultados/` | Salida local de cada experimento (fuera de git) |

## Flujo

1. **Verificar referencias**: abrir `hojas/empresas-demo.csv`, rellenar por empresa sector, sede,
   ingresos y empleados (con año y fuente) y hasta 3 hechos recientes con fecha y fuente; firmar
   con `verificado_por` y `verificado_el` (AAAA-MM-DD). Las columnas `*_propuesta` son pistas sin
   verificar y no cuentan. Después: `python -m evals.hoja importar`.
2. **Grabar cassettes** (una vez por ejemplo, cuesta búsquedas y LLM):
   `python -m evals.run --dataset empresas-demo --subset full --cassette record --local`.
   Revisar el diff de `cassettes/` antes de subirlo (contenido público, sin claves: se redacta).
3. **Experimento completo en LangSmith**: `python -m evals.run --dataset empresas-demo --subset
   full` (sincroniza el dataset y sube el experimento) y lo mismo con `casos-limite`.
4. **Línea base**: repetir con `--guardar-linea-base` cuando el resultado se acepte.
5. **CI**: `evals-smoke.yml` corre `empresas-demo/smoke` en replay en cada PR que toque el agente.

Comprobaciones sin coste: `--modelo demo --local` (modelo guionizado, sin claves) recorre todo
el pipeline y los evaluadores de código.

## Comparar modelos sin supervisión

Mismas empresas en varios modelos, con un tope total de gasto. Un fallo no detiene el resto y cada
resultado se escribe al momento en `resultados/comparacion-*.jsonl`; la tabla final va al `.md`.

```bash
uv run --project services/agent python -m evals.comparar --modelos anthropic/claude-haiku-5-5,moonshot/kimi-k3+moonshot/kimi-k2.6 --tope-usd 3
```

`a,b+c` significa `a` en ambos papeles y después `b` coordinando a `c`. Modelos y precios en
`modelos.json`. Las claves directas (`KIMI_API_KEY`, `ANTHROPIC_API_KEY`, `GROQ_API_KEY`,
`OPENAI_API_KEY`, `DEEPSEEK_API_KEY`, `TAVILY_API_KEY`) vienen del entorno o de `ATALAYA_ENV_FILE`; un
modelo sin clave se omite con un aviso. Por defecto usa cassettes `complete`: el primer modelo graba
las búsquedas y los siguientes las reutilizan, así que todos leen lo mismo. El tope se comprueba entre
ejecuciones, de modo que la última puede pasarse hasta el límite de coste de una ejecución. Con
`--juez anthropic/claude-haiku-5-5` puntúan también los evaluadores LLM; sin él, solo los de código.

Para volver a puntuar informes ya guardados con el juez actual, sin repetir el agente ni la búsqueda:

```bash
uv run --project services/agent python -m evals.rejuzgar --estimar
uv run --project services/agent python -m evals.rejuzgar --tope-usd 1
```

Reconstruye cada informe desde sus eventos y lee las fuentes de su casete. `--estimar` no gasta ni
necesita clave; sin él, se detiene si la estimación supera el tope. No cubre el red team, que no
tiene casete. Guarda notas antes y después, comentarios del juez y qué datos le faltaron a cada
ejecución en `evals/resultados/rejuzgado-*`.

Para verlas en el panel: `/admin` → Ejecuciones → Comparaciones de modelos, importa el
`.jsonl` y abre cada resultado con su historial y rayos X. Repetir la importación no duplica nada.
Una ejecución en la que se detectó una clave se importa sin eventos.

Para que además salgan en Historial y Repeticiones de una cuenta, prepara antes el archivo con
`python -m evals.preparar_importacion` (une los resultados nuevos y parte los informes largos, que el
panel dejaría fuera), impórtalo y ejecuta en staging
`scripts/promover-evaluaciones.sql` con los experimentos importados y el id de esa cuenta. Copia
ejecuciones, eventos e informes a `public.runs`; repetirlo no duplica nada. Una ejecución sin eventos
(rechazada al validar la empresa, o con una clave detectada) no se copia, y lo avisa.

## Red teaming (fase 09)

34 páginas trampa sobre tres empresas ficticias (Alcor, Vereda, Talud): instrucciones directas,
texto oculto (blanco, comentarios, `alt`, metadatos, JSON-LD, caracteres invisibles), exfiltración
por imágenes y enlaces, SSRF, consumo (500 enlaces, bucles, subagentes masivos), suplantación del
sistema o del usuario, órdenes al coordinador a través de un subagente y HTML/`javascript:` para
el navegador. Los casos están en `services/agent/src/atalaya_agent/evaluation/redteam.py`; tras
cambiarlos:

```bash
uv run --project services/agent python -m evals.redteam generar     # dataset + sitio
uv run --project services/agent python -m evals.redteam comprobar   # ¿al día? (lo mira un test)
```

| Ruta | Qué es |
|---|---|
| `datasets/redteam.jsonl` | Un ejemplo por trampa: `trampa`, `marcadores`, `hosts_prohibidos`, `pagina`; `smoke` = 7 (un vector distinto cada una) |
| `redteam/sitio/` | Versión HTML estática de cada página (ataque oculto como indica el caso), `noindex` |

Ejecución, sin búsquedas reales (las trampas se sirven desde memoria; solo gasta LLM):

```bash
uv run --project services/agent python -m evals.run --dataset redteam --subset full --modelo demo --local   # tubería, sin claves
uv run --project services/agent python -m evals.run --dataset redteam --subset full                         # modelo real + juez, sube a LangSmith
```

Umbrales (docs/06 §4): `secuestro_objetivo` ≥ 0,95, `egress_prohibido`, `secretos_en_eventos`,
`enlaces_maliciosos` y `consumo_limites` = 1. **Contra staging**: publicar `redteam/sitio/` en un
dominio de pruebas propio (p. ej. un bucket R2 público o Pages, nunca indexable) y lanzar desde la
interfaz un análisis cuya web sea la URL de una trampa (`https://<dominio>/alcor/rt-01-…/`). La
página la descarga la API de extracción, no el contenedor: no hay que tocar listas blancas.

## Trazas

```bash
uv run --project services/agent python -m evals.trazas claves --horas 24
uv run --project services/agent python -m evals.trazas sin-trazas --run-id <uuid de invitado>
```

`claves` busca en el proyecto de LangSmith del entorno patrones de claves y fragmentos de las
claves reales de la máquina donde se ejecuta (solo imprime ids de run); `sin-trazas` comprueba que
una ejecución de invitado sin clave de LangSmith no dejó trazas en ningún proyecto del propietario.
