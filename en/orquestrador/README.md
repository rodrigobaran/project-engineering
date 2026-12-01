<!-- mirror of orquestrador/README.md sha256:8a88601d90cac60a92ee95983655b6235b84edbb8ccbd8d95b1b1f8e4205d484; edit the Portuguese source first -->
# Orchestrator

The engine that takes a task from triage to merge, decided in ADR 0002
(`docs/decisoes/0002-orquestrador-deterministico.md`). It is being built in small PRs. The core decides
**who serves each role and how much that may cost** and is tested with no network and no spend. The first
vendor client, Anthropic's, already makes real calls.

## What exists so far

- **`roteamento.toml`:** primary and substitutes for each role, with each model's price, context and maximum
  output. Money is read as `Decimal`, never through `float`.
- **`fabrica/roteamento.py`:** reads the file with strict checking (an unknown field is an error) and removes
  from the queue, with the reason, every candidate that cannot serve:
  - a model with no declared price or context;
  - a model whose price has expired (`valido_ate` in the past);
  - a reviewer from the same vendor as the PR's author;
  - a model that requires data retention, in a client project with personal data;
  - input above 70% of the model's context.

  The review role comes from the author's vendor: `papel_de_revisao` finds the single role that reviews (`pr`
  or `seguranca`) PRs from that vendor, and asking for another author's role is an error.
- **`fabrica/custo.py`:** the cost ledger with reservations and the ceilings per task, per day and per month
  (`ORQ_TETO_TAREFA_USD` and `ORQ_TETO_DIA_USD`, without which no call is made, and `ORQ_TETO_MES_USD`, which
  is US$ 100 when unset). Decided in ADR 0003.
- **`fabrica/estado.py`:** where the ledger lives. On GitHub, in the private state repository
  (`ORQ_ESTADO_REPO`, `ORQ_ESTADO_TOKEN` and, if not `main`, `ORQ_ESTADO_BRANCH`). In a local folder, for the
  contract and the tests.
- **`fabrica/chamada.py`:** one role call with input counting, ceiling, retry, substitute and output
  validation against the schema. The client that talks to the vendor comes in as a parameter, and a model
  whose vendor has no client is skipped, with the reason.
- **`fabrica/anthropic.py`:** the client for Anthropic's API, standard library only
  (`fabrica/transporte.py`). It counts the input with `count_tokens`, calls with streaming and asks for
  structured output when the role has a schema. The key comes from `ANTHROPIC_API_KEY`.
- **`fabrica/contrato.py` and the `contrato` workflow:** one real, minimal call to Haiku, triggered by hand,
  that checks whether the test responses still match the API. It costs less than US$ 0.001.

```
python -m fabrica roteamento                      # order per role and who is left out
python -m fabrica roteamento --dado-pessoal --autor openai --tokens 400000
python -m fabrica contrato anthropic              # real call; needs ANTHROPIC_API_KEY
```

## Why not the official SDK

Anthropic's SDK would be a new dependency, and the factory uses only the standard library (a dependency calls
for an ADR). It also retries on its own, which would duplicate the rule in `chamada.py`. The price is keeping
the response format by hand. That is what the test responses in `tests/respostas/anthropic/`, built from the
documentation, and the contract, which checks that format against the real API, are for.

Anthropic's server-side `fallbacks` stays off. On a refusal, it would switch models inside the call itself,
at another price, outside the routing table and the ledger. The switch is made here, in the open.

## The ceiling uses the maximum cost, not the expected one

Before each attempt, the ceiling adds what the task, the day and the month have already spent to the
**most** the call can cost: the counted input plus the maximum output requested, at the price of the tier
that applies to that input. On Anthropic, the input counts at the cache-write price, double, because that is
the most it can cost. The price is sometimes blocking a call that would have fit.

Spending only goes over the ceiling in one case: when the vendor's input count, which is an estimate, comes
in below what it bills. Then the real cost goes over the maximum, and the call stops with `ErroCusto`, but
after the charge.

The input is counted by each candidate's vendor, before the first attempt on it, because each vendor has its
own tokenizer. Anthropic's count is an estimate, so it gets a 2% upward margin. The same count decides whether
the input fits in 70% of the context.

In practice, `max_saida` is a cost decision. With 128 thousand output tokens, one Fable 5.2 call can cost
US$ 5.12, more than the ceiling for a task (US$ 5). Each role will ask for the output it needs.

When the ceiling is hit, the task stops. The orchestrator does not silently switch to a cheaper model,
because that would trade quality for budget without anyone seeing it.

## How a call ends

| Situation | What happens |
|---|---|
| Valid response | The output comes back, and the real cost settles the reservation |
| 429 or 529 (rate limit, overload) | Waits for `retry-after` (or `espera_padrao_s`) and tries again; on the second failure, goes to the substitute. Not billed |
| 408, another 5xx, network drop or response that stops midway | Same rule, but counts the maximum (`incerto`): the request may have been processed, and there is no way to know what was billed |
| Response without usage (`usage`) | The output comes back, and the maximum counts (`incerto`) |
| `retry-after` above `espera_maxima_s` | Goes straight to the substitute, without waiting |
| Refusal | Same rule as a transient error. The usage the vendor reports counts toward spending; with no usage, the maximum counts |
| Output outside the schema | Tries again and then the substitute. The output is never repaired, and the bad one is paid for too |
| Output truncated at `max_saida` | Stops without switching, and pays: the role's limit is wrong, and another model would hide that |
| Console spend limit (Anthropic's 429) | Stops without switching: it is a ceiling, not a failure |
| Any other error (invalid key, malformed request) | Stops without switching: switching vendors would hide the defect. A refusal of the request before generating (400, 401, 403, 404, 413) is not billed; anything else, including an error outside an HTTP response, counts the maximum |
| Redirect (3xx) | Stops without switching and without following: following would carry the API key to another address |
| Ceiling hit | Stops before calling, without reserving |
| Open reservation for the task | `PrecisaHumano`, without calling: an earlier run stopped between the call and the settlement |
| Vendor without a client | The model is skipped, with the reason |
| Nobody can serve | `PrecisaHumano`, with each model's reason |

## The cost ledger

One file per UTC month, `custo/AAAA-MM.jsonl`, append-only, in the private state repository. Each attempt
becomes two lines:

- **`reserva`** (reservation), before the call: id, task, role, vendor, model, attempt, SHA and the maximum
  cost. Reading the file, adding up the spend, checking the three ceilings and writing the reservation are a
  single step. The write sends the `sha` of the file that was read; if another process wrote first, GitHub
  refuses, and the step starts over, adding up again. The call only goes out after the reservation is written.
- **`liquidacao`** (settlement), afterwards: the result, the tokens (input, output, cache reads and writes),
  the cost and the duration. One per reservation, in the file for the reservation's month.

Spending is the sum of the settlements plus the open reservations, at the maximum. When a write gets no
response, the ledger is read again before retrying, so the same line is not written twice. An unreadable line
in the ledger is an error: without the whole ledger, there is no way to know the spend.

The day and the month are the reservation's, in UTC. The task ceiling reads the current month and the one
before; a task that started earlier than that goes to the owner.

**Month rollover.** The first reservation of a month writes a `virada` (rollover) line into the previous
month's file, with that file's `sha`, and only then writes its own. After the rollover, the closed month
accepts no reservation: a run whose clock is behind stops, instead of writing into the old month while another
run already spends in the new one. The rollover starts from the rollover of the last month that has a file,
even with months without any reservation in between, and carries forward the reservations still open, from any
month, and the start of each task seen in the last year. An open reservation from an earlier month counts in
the current month and blocks its task until it is closed.

**What the owner closes by hand.** The vendor's console is the source of truth. An open reservation (the run
stopped between the call and the settlement) is closed with a `liquidacao` line with result `manual` and the
console amount. An `incerto` settlement gets a `conciliacao` (reconciliation) line, with the same id and the
console amount. Both go in a commit to the state repository.

The reasons for each model switch come back in the call's result (`Resultado.motivos`), for the PR
description, and in `PrecisaHumano`.

## Prices

Prices were checked on 2026-11-20, in US$ per million tokens. Each price in `roteamento.toml` declares its
`fonte` (source) and the day it was checked (`conferido_em`); without both, the file does not load. When the
vendor announces a launch price, the later price applies: Gemini 4 Argon's doubles on 2026-12-01, and Gemini
3.8 Flash's on 2027-01-01. If a price with an announced end ever applies, `valido_ate` gives its last day, and
after it the model leaves the queue until the new price comes in. A price checked more than 90 days ago shows
up as a warning in `fabrica roteamento`. Changing a price is a PR that cites the source, and the price test
changes with it.

Three vendors bill the whole call at a more expensive tier when the input is long: Anthropic on Haiku 5.5,
above 100 thousand tokens; xAI, from 200 thousand; and OpenAI, above 272 thousand. The tier looks at the input
plus cache reads and writes, and inside it cache reads are billed as input, the safe side.

Cache writes have their own price (`cache_escrita`) only where they cost more than input: on Anthropic, double,
which is the price of a write with a 1-hour TTL. The factory's client does not ask for caching; if the API
writes anyway, the write is billed at that price.

## Not here yet

- The Google, xAI and OpenAI clients. Until then, their models are skipped: triage has no substitute, and
  the review of a PR written by Claude ends in `PrecisaHumano`.
- Each role's effort and output limit, which come with the flow.
- The executor for agent roles (Claude Code and Codex on the runner) and the budget for each run.
- The GitHub flow: labels, `plano.md`, check runs, the limit of 3 CI failures and the GitHub App.
- The state repository itself (`fabrica-estado`), the workflow that runs in it, and the App: those are the
  owner's actions and the next PRs of ADR 0003.
- A command to see the month's spend and open reservations.
