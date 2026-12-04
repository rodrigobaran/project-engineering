# Classes de risco

A classe decide se o Rodrigo é chamado. Por isso ela é calculada sobre o diff, por regra
(`python -m fabrica classe`), e não pela opinião de um LLM. A triagem pode declarar uma classe antes
do código existir; vale a mais severa. Se o diff exige classe acima da declarada, o PR volta ao portão.

| Classe | Gatilho (qualquer um basta) | Ok do Rodrigo | Implementador | Revisor (N10 vale para todas) |
|---|---|---|---|---|
| A | Caminho de portão; gatilho de ADR (dependência, runtime, deploy); caminho A do projeto | Obrigatório no `plano.md` | Opus 5.5 | Outro fornecedor, obrigatório |
| B | Muda código fora dos caminhos A | Não | Sonnet 5.5 | Outro modelo; outro fornecedor se tocar fluxo crítico |
| C | Todos os arquivos são documentação ou caminho C do projeto | Não | Sonnet 5.5 ou Haiku | Checklist curto |

Caminhos de portão (fixos, o projeto não remove): `.github/`, `.fabrica/`, `CODEOWNERS` e
`docs/CODEOWNERS`, `scripts/verificar`, `scripts/testar`, e as instruções e configurações que os agentes
leem, em qualquer pasta: `AGENTS.md`, `AGENTS.override.md`, `CLAUDE.md`, `CLAUDE.local.md`, `GEMINI.md`,
`.cursorrules`, `.windsurfrules`, `.windsurf/`, `.clinerules`, `.mcp.json`, `.agents/`, `.claude/`,
`.codex/`, `.gemini/` e `.cursor/`. Um `AGENTS.md` numa subpasta muda o comportamento do agente tanto quanto o da raiz; sem esta
regra, ele seria C por ser `.md`. Também são portão, em qualquer pasta, os arquivos que o git ou a máquina de
quem trabalha executam ou reinterpretam sozinhos (`.gitattributes`, `.gitmodules`, `.pre-commit-config.yaml`,
`.husky/`, os `.json` de `.vscode/`, `*.code-workspace`, `.devcontainer/`, `.envrc`, `.cargo/`, `.pnpmfile.*`, `pnpm-workspace.yaml`, `.rspec`, `tox.ini`, `tox.toml`, `pytest.ini`, `noxfile.py`,
`settings.gradle` e `.mvn/`) e a CI de outros serviços (`.gitlab-ci.yml`, `.circleci/`, `azure-pipelines*.yml`,
`Jenkinsfile`, `.buildkite/`, `bitbucket-pipelines.yml`, `.travis.yml`, `.woodpecker/`). Uma pasta de
portão vale também como a própria entrada: um link simbólico chamado `.claude` é portão.

Gatilhos de ADR: manifesto e lockfile de dependência (`package.json`, `package-lock.json`,
`pnpm-lock.yaml`, `yarn.lock`, `bun.lock`, `pyproject.toml`, `requirements*.txt`, `poetry.lock`,
`uv.lock`, `Pipfile`, `cpanfile` e afins), registro de pacotes (`.npmrc`), versão de runtime (`.nvmrc`,
`.node-version`, `.python-version`, `.tool-versions`) e deploy (`Dockerfile`, `docker-compose*`,
`compose.*`, `wrangler.toml`, `netlify.toml`, `vercel.json`, `fly.toml`, `Procfile`), em qualquer pasta,
também de Go, Rust, Ruby, PHP, Java e Deno (`go.mod`, `Cargo.toml`, `Gemfile`, `composer.json`, `pom.xml`,
`deno.json`, `deno.jsonc` e os lockfiles deles). Conservador de propósito: um bump de patch também cai em A até a CI
saber ler a versão. A lista completa está em `fabrica/classe.py`, na fábrica.

Testes nunca são C: remover ou enfraquecer teste é a forma mais comum de um agente passar na CI.
Editar um arquivo de teste é B, e o revisor procura enfraquecimento, mesmo dentro de `docs/` ou de um
caminho C do projeto. **Remover ou mover** um arquivo de teste é A. Conta como teste o que o `unittest`
descobre (`test*.py`), o que está em `tests/`, `test/`, `__tests__/` ou `e2e/`, e os nomes de teste de
outras linguagens (`*_test.go`, `*.test.*`, `*.spec.*`, `spec/`, `*_spec.rb`). A precedência é: portão, gatilho de ADR, caminho A
do projeto, teste, caminho B do projeto, C, B.

Na dúvida, o cálculo erra para cima:
- Padrões de A (portão, gatilho de ADR, caminho A do projeto) e o caminho B do projeto casam sem
  diferenciar maiúsculas, porque no Windows e no macOS `agents.md` e `AGENTS.md` são o mesmo arquivo.
  Padrões de C diferenciam.
- Um rename conta a origem e o destino: mover um arquivo de um caminho A para `docs/` continua A.
- Um nome de arquivo com quebra de linha não escapa dos padrões: `**` atravessa a quebra.
- Status do git que o cálculo não conhece é erro, não B.
- Um `.md` que o produto publica ou usa em execução não é documentação. Declare a pasta em `classes.b`
  do `projeto.toml` (uma página ou um post do site) ou em `classes.a`, quando errar ali é grave (um
  prompt, uma página que só o responsável aprova). O caminho B do projeto vence o C, inclusive o
  `classes.c` do próprio projeto.
