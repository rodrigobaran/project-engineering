<!-- mirror of docs/decisoes/0003-bracos-do-orquestrador.md sha256:9be3dcf21cde4f1f1c0e1a52bddde4a49a143d0669c05e21e3c7b5bedee4067d; edit the Portuguese source first -->
# 0003. The orchestrator's arms: cost ledger with reservation, where each role runs, identity and lock

Date: 2026-11-30 · Status: accepted (PR #14)

## Context
ADR 0002 decided the engine: flow in code, state in GitHub, direct API calls, a hard spending cap and a GitHub
App of its own. The core already exists and is tested without network (`roteamento.py`, `custo.py`,
`chamada.py`, `anthropic.py`). What is missing is what makes the engine act on its own: where it runs, where it
keeps what it spent, which identity it writes to target repositories with, and what stops it from running on
the orders of someone who should not give them.

The independent review of 2026-11-23 found four holes that must be closed first:
1. **The cap is not hard.** `autorizar` (`fabrica/custo.py`) reads the spend and lets the call through without
   reserving anything. Two simultaneous calls pass the cap together.
2. **The ledger vanishes.** The JSONL lives on the runner's disk and disappears when the run ends. On the next
   run the day's spend is back to zero.
3. **Unknown spend counts as zero.** When the request may have been billed but usage did not come back (vendor
   error mid-stream, malformed response, unexpected error), `chamada.py` records zero cost. Cache writes already
   count as doubled input, the safe side on price, but that inflates the input and can push the call into the
   long-input price tier.
4. **Nothing enforces the owner's ok.** Today agents open PRs with the owner's own token, and the ruleset
   requires 0 approvals.

There are two new constraints since ADR 0002:
- **Actions minutes.** The factory is public and does not pay for Actions. A private repository does, and the
  owner's account already spends close to the free plan's 2,000 minutes on the private projects it has.
- **Confidentiality.** Actions logs on a public repository are public. Task names, issue text and client names
  cannot appear there.

## Decision

1. **A private state repository.** The orchestrator runs in a private repository, `fabrica-estado`. It holds:
   - the orchestrator workflow, which checks out the factory at a fixed tag;
   - the secrets: the API keys and the App's private key;
   - the cost ledger.
   The factory stays public and code-only: no secrets, no task logs, no client names.

2. **The cost ledger lives in `fabrica-estado`, with a reservation before the call.**
   - One file per UTC month: `custo/AAAA-MM.jsonl`, append-only. *Update of 2026-12-01, in the ledger PR:* a
     single file, `custo/livro.jsonl`, which starts with an `abertura` (opening) line holding the month. On the
     month rollover, the ledger is copied to `custo/arquivo/AAAA-MM.jsonl` and restarts with an opening that
     carries the open reservations and each task's history. With one file per month, each `sha` protected only
     its own file, and the independent review found three ways for two runs to pass a ceiling together at the
     month rollover.
   - The GitHub contents API rewrites the whole file and only accepts the write if the `sha` sent is the
     current file's. It is optimistic version control, not a mutex, and it needs no new service or dependency:
     it is `urllib` against the API the factory already uses.
   - **Authorizing and reserving are a single step.** Read the file, sum the spend, check the three caps (task,
     day, month) and write the `reserva` line, with a unique id and the call's maximum cost. If the write is
     rejected because another process wrote first, the step starts over: reread, sum again and check the caps
     again. An already authorized reservation is never reapplied onto a newer file.
   - **The call only goes out after the reservation has been written.**
   - **Settlement:** after the call, a `liquidacao` line with the reservation id and the real cost, in the file
     of the reservation's month. Each reservation has at most one settlement: a second one is an error.
   - **Lost write response:** if the API does not answer, the orchestrator rereads the file and looks for its
     own id before retrying, so as not to write the same reservation twice.
   - **Resumption:** when resuming a task, an open reservation of that task is treated as a call that may have
     been sent. The call is not blindly repeated: the reservation stays open, and the task goes to
     `precisa-humano`.
   - **Spend = settlements + open reservations.** A reservation with no settlement counts at the maximum until
     the owner closes it by hand, with the console's figure. That is the safe side.
   - **Unknown cost = maximum.** Every case where the request may have reached the vendor and usage did not
     come back settles at the maximum, with the result `incerto`: network drop after sending, error mid-stream,
     malformed response, unexpected error. The vendor console remains the source of truth, and reconciliation
     is manual.
   - **Period boundaries:** the day cap uses the reservation's UTC day and the month cap, the reservation's UTC
     month. The task cap reads the current and the previous month's files; a task that spans more than a month
     goes to `precisa-humano`. An open reservation from a previous month keeps counting until it is closed.
   - A negative cost is an error. Cache writes get their own field and price, in the maximum cost too.
   - **Monthly cap in code**, `ORQ_TETO_MES_USD=100`, besides the task and day caps. In some consoles the
     US$ 100 limit only warns.
   - **Remaining limit:** the maximum cost depends on the input count, which at Anthropic is an estimate with a
     2% margin. When the real cost exceeds the maximum, `chamada.py` already records it and stops, but after
     the charge. Shadow mode measures the gap between count and real usage, and the margin is adjusted with
     that number.

3. **One run per target at a time.** The workflow uses `concurrency` per target repository, without cancelling
   the run in progress. That is not enough for the money: different targets run in parallel and share the day
   and month caps, and by default the Actions queue keeps only one pending run per group. What protects the
   money is the lock in item 2.

4. **Where each role runs.**
   - **Triage, planner and reviewers** are one API call each. They run in the `fabrica-estado` workflow, in
     short minutes, and go one by one through the reservation in item 2.
   - **The implementer** is a headless coding agent (Claude Code or Codex) that makes many calls on its own. The
     reservation alone does not cut it off: reserving US$ 3 does not stop the agent from spending US$ 8. So it
     runs in a `fabrica-estado` job like this:
     - **A meter in front of the agent.** The job starts a local proxy, standard library only, that holds the
       API key, forwards the agent's calls to the vendor, adds up the cost of each response and refuses the next
       call when the run's budget is spent. The agent points to the proxy through the API base URL and never
       receives the key. That is the per-run cutoff, and it is also the credential separation of ADR 0002,
       item 8.
     - **Isolation.** The agent and the tests it runs sit in a container without the API key, without the App
       key, without write access to the ledger, and with network egress only to the proxy and to what the task
       requires. The exact list comes in the executor PR.
     - **Reservation of the run's whole budget** (US$ 3) in the ledger before starting, so that the day and month
       caps see the run from the start. The settlement at the end uses the meter's total.
     - `timeout-minutes` on the job, and an API key for the executor only, in a separate console workspace or
       project with its own spending limit, as a second barrier.
     - **No meter, no phase 2.** Until it exists, the implementer's cap is not hard.
   - Running the implementer on the owner's machine, with the subscriptions already paid for, waits until after
     shadow mode, with numbers in hand. If it comes, it will be in an isolated environment (virtual machine or
     container, with its own user), never on the work machine, which holds the owner's personal and
     professional data. Before that, the subscriptions' terms of use for automation must be checked.

5. **Identity: the factory's GitHub App.**
   - Permissions: write on `contents`, `pull_requests`, `issues` and `checks`, read on `metadata`. No
     `administration` and no `workflows`: the App does not change rulesets or files in `.github/workflows/`.
   - With `contents`, the App can still change scripts that CI runs. The known ones (`scripts/verificar`,
     `scripts/testar`, `.github/`) are already class A in `fabrica/classe.py`, and the target declares the others
     in `projeto.toml`. Class A never goes in without the owner.
   - Installed only on `fabrica-estado` and on the target repositories. Each run's token is requested for a
     single repository and lasts 1 hour.
   - The App opens the PR. Commits carry the owner as author and committer, and the PR description records
     vendor, model and cost of each role (ADR 0002, item 7).
   - **The owner's approval becomes enforced by the target's ruleset**, and that only holds with all of this
     turned on: PR required, 1 approval, CODEOWNERS review with the owner owning every path, approval dismissed
     on every new push, approval of the latest push required, and no bypass for the App.
   - **Merging is always the owner's** until the end of phase 4. Automatic merge of class C, if it comes, is
     another ADR.

6. **Lock: who can trigger it, and where the output goes.**
   - The orchestrator only starts from `workflow_dispatch` or from a label (`fabrica:triagem`) applied by
     someone with write permission on the target. The script checks that permission through the API before
     spending.
   - No orchestrator workflow uses `pull_request_target` or runs on fork PRs.
   - The public factory has no orchestrator workflow.
   - **What comes out of a target goes back only to the same target:** comment, `plano.md`, PR and check run go
     to the repository the issue came from. Nothing goes to the public factory or to another target, and each
     run's single-repository token reinforces that.
   - Sending target content to vendors follows the personal-data rule of ADR 0002.
   - Issue text, comments and diffs still enter prompts as delimited data, never as instructions (ADR 0002,
     item 8). Delimiting does not prevent prompt injection; that is why the defense that counts is item 4: the
     agent has nothing with which to leak a key or spend beyond its budget.

7. **In phases, each with an exit criterion.**

| Phase | What it turns on | Leaves the phase when |
|---|---|---|
| 0. Prerequisites | Redirect blocking in the transport, ledger with reservation, reviewer derived from the author | Network-free tests prove that two simultaneous authorizations do not pass the cap together, that the ledger survives between runs and that unknown cost counts the maximum |
| 1. Shadow | Triage and plan on real issues; `plano.md` goes as a comment. No code is written | 10 issues, a useful plan in at least 7 by the owner's judgement, cost per task and count error measured |
| 2. Implementer | Only after the lean CI profile in the standard and with the meter and container of item 4. The App opens the PR as a draft. A task whose diff is class A stops at `precisa-humano` | 5 class B or C PRs accepted, minutes and cost measured |
| 3. Reviewer | Check run from a reviewer of another vendor; limits of 3 CI failures and 2 rejections | The full loop runs without intervention up to the approval request |
| 4. Class A | Class A implementer (Opus 5.5) and security reviewer | Completes the 10 bake-off tasks of ADR 0002 |

## Alternatives considered
| Option | Why not |
|---|---|
| Run the orchestrator in the public factory, where Actions is free | The log is public: issue text and client names would be in view. And the secrets would live in the repository that receives outside PRs |
| Ledger in Actions cache or artifacts | The cache can be evicted, and neither has conditional writes: it cannot serve as a lock |
| Ledger in an issue comment | Append-only, but without conditional writes: two runs write together |
| Ledger in an external database (SQLite on a server, Supabase) | One more service to maintain and protect, and a new dependency against ADR 0001 |
| Only Actions `concurrency`, without a lock in the ledger | Different targets run in parallel and share the day and month caps |
| Implementer with its own key and only the console limit, without a meter | The console limit is monthly, only warns at some vendors, and the agent would hold the key |
| Implementer on a self-hosted runner on the owner's machine, now | Saves minutes and uses the subscriptions, but puts an agent that reads untrusted text on the machine with the work data. The flow also stops when the machine is off. Waits until after shadow mode, isolated |
| Ready-made cloud agent (Codex cloud, Claude Code on the web) as implementer | Possible as an executor, not as the engine (ADR 0002). It remains to check whether it can be triggered and its cost measured programmatically. Enters the phase 2 comparison if the runner's cost weighs |
| Two ADRs: one for money, another for execution, identity and lock | Neither half alone lets the orchestrator act safely, and the phases cross both |
| The owner's personal token instead of the App | That is what happens today: the PR author is the approver, and the ok cannot be required |

## Owner's decisions (2026-11-30)
1. **State repository:** `fabrica-estado`, private.
2. **Monthly cap in code:** `ORQ_TETO_MES_USD=100`, across all vendors, to start.
3. **Budget for one implementer run:** US$ 3, below the US$ 5 task cap.
4. **Shadow mode exit:** 10 real issues, with a useful plan in at least 7.
5. **Where the phase 2 implementer runs:** in `fabrica-estado`, which keeps secrets and log in one place.
6. **Minutes:** phase 2 only starts after the lean CI profile in the standard.
7. **A single ADR.** Money, execution, identity and lock go together, because none of them alone is enough for
   the orchestrator to act.

## To check before the code
- The exact code with which the GitHub contents API rejects a write with a stale `sha`; the network-free test
  records that response.
- **The GitHub plan of the targets.** Rulesets and branch protection on a personal account's private repository
  require a paid plan. Without it, the approval in item 5 does not exist on private targets, and phase 2 does
  not start.
- Whether each vendor's console allows a workspace or project with a spending limit that cuts off, not just
  warns.
- How Claude Code and Codex accept an API base URL in headless mode, for the meter in item 4.
- The subscriptions' terms of use for automation, before any executor outside the API.

## Consequences
- The cap becomes hard for role calls, with the remaining limit of the input count. For the implementer, it
  becomes hard once the meter exists. The cost is two GitHub API writes per call, and sometimes blocking a call
  that would have fit.
- `orquestrador/README.md` currently says spend never exceeds the cap. The ledger PR fixes that sentence.
- Spend sits in one place, private, auditable and versioned. The owner closes open and uncertain reservations by
  hand.
- The public factory holds no secrets once the forbidden-terms check leaves CI.
- The owner's ok becomes required by the ruleset on the targets. In the factory itself it stays pending until
  the agents that work on it also use the App.
- The orchestrator now depends on the GitHub API to spend: if it is down, nothing is called. That is the safe
  side.

## PRs that come out of this ADR
1. `fix(transporte): bloquear redirecionamentos` (prerequisite).
2. `feat(custo): livro com reserva e trava no repositório de estado`: replaces the on-disk `Livro`. With
   network-free tests: simulated race with a rejected write, re-authorization after the rejection, lost
   response, double settlement, resumption with an open reservation, day and month boundaries, unknown cost,
   negative cost, cache writes.
3. `fix(roteamento): revisor derivado do autor; validade dos preços`.
4. `feat(orquestrador): cliente do Google`, so that phase 3 has a reviewer.
5. `feat(orquestrador): modo sombra`: `orquestrar.py` with triage and plan, the permission lock and the example
   workflow for `fabrica-estado`.
6. `feat(orquestrador): medidor e contêiner do implementador` (before phase 2).
7. `feat(orquestrador): executor do implementador` (phase 2).
8. `feat(orquestrador): check run do revisor e limites do laço` (phase 3).

Owner's actions, outside PRs: create `fabrica-estado`, create the App with the permissions in item 5, install it
on the targets, put the keys in the `fabrica-estado` secrets, turn on in each target's ruleset the rules of
item 5.
