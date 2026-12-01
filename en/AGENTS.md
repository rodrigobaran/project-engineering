<!-- mirror of AGENTS.md sha256:dbd788d6c91e18f5fe2e0ef14ff07651a0c157903e549e494b2a496f1138b3f9; edit the Portuguese source first -->
# Instructions for agents: the factory

This repository is the gate for all the others: every change here is class A and needs Rodrigo's ok.

## Master rule: authorship

- No agent appears as author or co-author of a commit: no `Co-Authored-By`, no session line,
  no agent identity as author or committer. The author is Rodrigo.
- Who wrote what (which agent, which model) is recorded in the PR description, not in the commit.

## How to change

- Propose first: the content of the commit, the message and the alternatives considered. Nothing goes to
  GitHub without Rodrigo's ok for that commit.
- Class A and anything that calls for an ADR: show what you intend to do and the other options before writing code.
- No runtime dependencies: Python 3.11+ standard library only. A new dependency requires an ADR.
- A change in `padrao/`, `camadas/` or `papeis/` changes the behavior of every project at the next
  sync. Say in the PR which projects it affects.
- Decisions go in `docs/decisoes/`.
- Before every push, the forbidden terms: with the hook on (`git config core.hooksPath ganchos`), `git push`
  checks on its own; without it (cloud agent), run `python -m fabrica pre-push --base origin/main` and do not
  push if it fails. The list comes from `FABRICA_TERMOS_ARQUIVO` or `TERMOS_PROIBIDOS` in the environment,
  never from a file in the repository. Never write a term from the list in a file, commit, branch or PR.

The rules for the software the factory creates are different and live in `padrao/`.
