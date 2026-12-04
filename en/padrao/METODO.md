<!-- mirror of padrao/METODO.md sha256:14086d6a0c847310f489a768fb87944801561d28b6e8abdbd5ffdc2c7b226385; edit the Portuguese source first -->
# The agent's working method

1. **Before editing:** find the entry point, the current implementation and the tests. Write in one
   sentence the observable result and the behavior that must be preserved.
2. **While working:** reuse what already solves the problem. Every changed file contributes to acceptance.
   Side refactoring goes to another PR.
3. **Before delivering:** reread the diff as a reviewer. Look for dead code, unused parameters, needless
   abstraction, error handling that hides a failure and tests that pass with the behavior broken.
   Run `verificar` and `testar` and record the real result in the PR.
4. **Independent review:** the reviewer receives the task, the acceptance criterion, the diff and the CI log.
   Each finding points to a file, an input that breaks it and the consequence. A finding without a concrete
   scenario does not block.

## What each class requires

The computed class (`padrao/CLASSES.md`) sets the size of the ritual. Every class goes in through a PR with
green CI (N1); the rest shrinks with the risk. Applying the class A ritual to every change spends the owner's
and the reviewers' time on what does not need them.

| | A | B | C |
|---|---|---|---|
| Plan | Complete, with the owner's ok before the code | Short, no ok | Not needed: the task is enough |
| PR description (N5) | Expected result, evidence, alternatives considered, affected projects | Expected result and evidence | One sentence: what changes and why |
| Review (N10) | Another provider, findings in the PR, rounds until it approves | Another model (another provider if it touches a critical flow), until it approves | Short checklist, one round |
| Merge | By the owner, after reading | By the owner, after the review approves | Automatic with green CI, once CI computes the class; until then, by the owner, with no plan to read |

- The most severe of the declared and the computed class applies. If the diff moves up a class midway,
  the ritual moves up with it.
- C changes on the same subject (text, documentation, example) may go together in a single PR.
- Authorship (which agent, which model) goes in the PR description in every class (N11).

Forbidden to the agent: editing `.fabrica/` (it is changed in the factory), removing an assertion or a test
without saying why in the PR, publishing or sending anything outside the repository.
