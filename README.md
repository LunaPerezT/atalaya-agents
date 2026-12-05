# atalaya-agents

Código de la imagen Docker del agente de **Atalaya**: un servicio FastAPI con agentes profundos
(LangChain `deepagents`) que investigan una empresa con información pública y entregan un informe
con citas.

Este repositorio contiene **solo** lo que entra en la imagen y lo necesario para construirla y
publicarla. El resto del proyecto (interfaz, gateway, datos, tests, evaluaciones y despliegue)
vive en un repositorio privado que incluye este como submódulo.

| Carpeta | Contenido |
|---|---|
| `agent/` | Servicio del agente: `Dockerfile`, dependencias (`uv.lock`), código (`src/`), skills y la CA pública de Supabase (`certs/`) |
| `mcp-placsp/` | Servidor MCP de solo lectura sobre los datos abiertos de la Plataforma de Contratación del Sector Público |
| `mcp-sanciones/` | Servidor MCP de solo lectura sobre listas públicas de sanciones (UE, ONU, OFAC, Reino Unido) |

`.gitignore` es una lista blanca: cualquier archivo fuera de esas carpetas queda fuera del
repositorio aunque se haga `git add -A`.

## Construir la imagen

La raíz del repositorio es el contexto de build:

```bash
docker build -t atalaya-agent -f agent/Dockerfile .
```

La imagen se ejecuta como usuario sin privilegios (`10001`), sin `pip` ni compiladores, y arranca
con el sistema de archivos en solo lectura (solo `/tmp` escribible). Responde en `/health`.

## Imagen publicada

La CI (`.github/workflows/imagen.yml`) publica cada commit de `main` en:

```
ghcr.io/lunaperezt/atalaya-agent:<sha del commit>
```

con una atestación de procedencia (SLSA) y otra de SBOM (CycloneDX), firmadas con Sigstore.
Despliega siempre por digest (`@sha256:…`), nunca por etiqueta, y verifica la atestación antes:

```bash
gh attestation verify oci://ghcr.io/lunaperezt/atalaya-agent@sha256:<digest> \
  --repo LunaPerezT/atalaya-agents \
  --signer-workflow LunaPerezT/atalaya-agents/.github/workflows/imagen.yml \
  --source-ref refs/heads/main \
  --source-digest <sha del commit> \
  --deny-self-hosted-runners
```

## Comprobaciones de la CI

En cada pull request y en `main`:
- gitleaks sobre todo el historial;
- `ruff check`, `ruff format --check`, `mypy` y `pip-audit` de cada servicio;
- build de la imagen, usuario no root, sin `pip`, arranque en solo lectura con `/health`;
- Trivy de vulnerabilidades y de secretos sobre la imagen.

Los pull requests no publican nada ni tienen permisos de escritura.

## Seguridad

Si encuentras una vulnerabilidad, **no abras un issue público**: comunícala por
[aviso privado de seguridad](https://github.com/LunaPerezT/atalaya-agents/security/advisories/new).

La seguridad del agente no depende de que este código sea secreto: el contenido externo se trata
como dato y nunca como instrucción, las credenciales viven en una bóveda en memoria por ejecución
y nunca llegan al modelo, no hay ejecución de código y la salida de red pasa por una lista blanca.
