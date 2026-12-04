<!-- mirror of padrao/CLASSES.md sha256:ea971e7a1feb9d76386aaf733a98cdabfef2f29e1e3954cfcdba84e8dc14518a; edit the Portuguese source first -->
# Risk classes

The class decides whether Rodrigo is called in. That is why it is computed from the diff, by rule
(`python -m fabrica classe`), and not by an LLM's opinion. Triage may declare a class before
the code exists; the more severe one wins. If the diff requires a class above the declared one, the PR goes back to the gate.

| Class | Trigger (any one is enough) | Rodrigo's ok | Implementer | Reviewer (N10 applies to all) |
|---|---|---|---|---|
| A | Gate path; ADR trigger (dependency, runtime, deploy); the project's A path | Required in `plano.md` | Opus 5.5 | Another vendor, required |
| B | Changes code outside the A paths | No | Sonnet 5.5 | Another model; another vendor if it touches a critical flow |
| C | Every file is documentation or a C path of the project | No | Sonnet 5.5 or Haiku | Short checklist |

Gate paths (fixed, the project cannot remove them): `.github/`, `.fabrica/`, `CODEOWNERS` and
`docs/CODEOWNERS`, `scripts/verificar`, `scripts/testar`, and the instructions and settings agents read,
in any folder: `AGENTS.md`, `AGENTS.override.md`, `CLAUDE.md`, `CLAUDE.local.md`, `GEMINI.md`,
`.cursorrules`, `.windsurfrules`, `.windsurf/`, `.clinerules`, `.mcp.json`, `.agents/`, `.claude/`,
`.codex/`, `.gemini/` and `.cursor/`. An `AGENTS.md` in a subfolder changes the agent's behavior as much as the root one; without
this rule, it would be C for being `.md`. Also gates, in any folder, are the files that git or the
developer's machine run or reinterpret on their own (`.gitattributes`, `.gitmodules`,
`.pre-commit-config.yaml`, `.husky/`, the `.json` files in `.vscode/`, `*.code-workspace`, `.devcontainer/`,
`.envrc`, `.cargo/`, `.pnpmfile.*`, `pnpm-workspace.yaml`, `.rspec`, `tox.ini`, `tox.toml`, `pytest.ini`, `noxfile.py`,
`settings.gradle` and `.mvn/`) and other
services' CI (`.gitlab-ci.yml`, `.circleci/`,
`azure-pipelines*.yml`, `Jenkinsfile`, `.buildkite/`, `bitbucket-pipelines.yml`, `.travis.yml`,
`.woodpecker/`). A gate folder also counts as the entry itself: a symbolic link named `.claude` is a gate.

ADR triggers: dependency manifests and lockfiles (`package.json`, `package-lock.json`,
`pnpm-lock.yaml`, `yarn.lock`, `bun.lock`, `pyproject.toml`, `requirements*.txt`, `poetry.lock`,
`uv.lock`, `Pipfile`, `cpanfile` and the like), package registry (`.npmrc`), runtime version (`.nvmrc`,
`.node-version`, `.python-version`, `.tool-versions`) and deploy (`Dockerfile`, `docker-compose*`,
`compose.*`, `wrangler.toml`, `netlify.toml`, `vercel.json`, `fly.toml`, `Procfile`), in any folder,
also for Go, Rust, Ruby, PHP, Java and Deno (`go.mod`, `Cargo.toml`, `Gemfile`, `composer.json`, `pom.xml`,
`deno.json`, `deno.jsonc` and their lockfiles). Conservative on purpose: a patch bump also lands in A until CI can
read the version. The full list is in `fabrica/classe.py`, in the factory.

Tests are never C: removing or weakening a test is the most common way for an agent to pass CI.
Editing a test file is B, and the reviewer looks for weakening, even inside `docs/` or a C path of the
project. **Removing or moving** a test file is A. A test is what `unittest` discovers (`test*.py`), what
is in `tests/`, `test/`, `__tests__/` or `e2e/`, and other languages' test names (`*_test.go`, `*.test.*`,
`*.spec.*`, `spec/`, `*_spec.rb`). The precedence is: gate, ADR trigger, the project's A path, test, the
project's B path, C, B.

When in doubt, the computation errs upward:
- A patterns (gate, ADR trigger, the project's A path) and the project's B path match
  case-insensitively, because on Windows and macOS `agents.md` and `AGENTS.md` are the same file.
  C patterns are case-sensitive.
- A rename counts both the source and the destination: moving a file from an A path to `docs/` stays A.
- A file name with a line break does not escape the patterns: `**` crosses the break.
- A git status the computation does not know is an error, not B.
- A `.md` the product publishes or uses at runtime is not documentation. Declare its folder in `classes.b`
  of `projeto.toml` (a page or a post of the site) or in `classes.a`, when a mistake there is serious (a
  prompt, a page only the owner approves). The project's B path wins over C, including the project's own
  `classes.c`.
