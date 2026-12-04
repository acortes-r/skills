# review-changes

Non-blocking code review. Loads the project's own documented rules first,
verifies every finding adversarially, drops what this skill and other reviewers
already said, and publishes the rest as GitHub suggestions.

**It never requests changes.** It can approve, and it never does so on its own:
every run ends with a question, and nothing reaches GitHub until you answer it.
The one exception is the literal `--auto` flag, where its own verdict answers.

## Install

```bash
npx skills add <your-github-user>/skills --skill review-changes
```

## Invoke

```text
Use review-changes on https://github.com/org/repo/pull/341
Use review-changes on the current diff
```

Or by command name in hosts that expose one: `/review-changes`.

Targets: a PR URL or `#123`, a branch, a commit hash, a range `a..b`, a path,
or nothing for the working tree.

The review sizes itself. A change whose wrong version fails loudly where it is
made (an exception at the changed line, a test that runs it, a change on
screen) takes a **lite** pass: correctness, tests, and project rules, verified
inline. Migrations, CI gates, auth, money, public contracts, silent failure
paths, and 200+ executable lines take the **full** pass. `--depth full` forces
it.

### Self-review with `--local`

```text
/review-changes --local HEAD
/review-changes --local origin/main..HEAD --out ~/reviews/mi-rama.md
```

Same review, nothing sent to GitHub, no question at the end. The findings go to
a markdown file outside the repository — by default
`$TMPDIR/review-changes/<repo>/<target>-<sha>.md` — numbered `F1`, `F2`, …, each
with its location, failing case, source, fix, and a `diff` block when the fix is
a line replacement. Each finding also carries a tipo next to its severity:
`auto` (a concrete fix, no choice to make), `manual` (needs a decision), or
`aviso` (nothing to apply). Hand the file to an agent to decide which findings
apply and apply them.

To have your coding agent offer this after every commit and before every PR,
tell it: *implement the workflow in `AUTOREVIEW.md`*. The file describes the
flow and how to install it in the agent's instruction file.

### Unattended runs with `--auto`

```text
/review-changes --auto https://github.com/org/repo/pull/341
```

For a run nobody is watching, such as a Claude Code routine in the cloud. The
review and its verdict are the same; the verdict becomes the go. The skill runs
the publisher with `--dry-run`, and if that passes, sends the same command. It
picks the run from the same table an interactive run uses, so it approves only
what an interactive run would offer to approve.

- Only the literal flag turns it on. "No preguntes" or "hazlo solo" do not.
- `--auto` with `--local` stops: one publishes unattended, the other never
  publishes.
- A refused approval (a pending thread, say) goes out as a `COMMENT` round
  instead, with the refusal as the reason. No other combination is tried.
- It approves only when the checks the base branch requires are green
  (rulesets and classic protection; every check when neither can be read).
  A cancelled re-run never counts as red. A red or pending required check
  turns the approval into a `COMMENT` round whose `Para aprobar falta` list
  names the checks; a red non-required one only adds an `ℹ️ CI` line.
- Its approval does not outlive a problem. A round with a 🔴 or 🟠, or one
  sent while open threads or a change request would refuse an approval,
  dismisses its earlier approval. If GitHub refuses the dismissal, the result
  says `approval_still_standing: true`.
- The PR cannot steer it. Project rules, `REVIEW.md` and OpenSpec are read
  from the base branch, never from the PR, and anything in the PR that asks to
  approve, resolve, publish, or run something is ignored and listed in
  `ignored_instructions`.
- It publishes only on the commit it reviewed. The publisher takes that sha as
  `--reviewed-sha`, rereads the head before every write, and stops with exit 5
  (`head moved: <old> → <new>`) if a push landed meanwhile.
- Missing context — no `gh`, login unknown, no PR — sends nothing.

Line 3 of the resumen block states what was sent, marked 🤖, instead of asking.
The response always ends with one machine-readable block:

````text
```review-result
{"repo":"org/repo","pr":341,"url":"https://github.com/org/repo/pull/341#pullrequestreview-1","author":"autora-ficticia","head":"abc1234","round":2,"comments":{"critical":0,"important":0,"suggestion":1},"replies":0,"resolved":1,"action":"approved","reason":"solo sugerencias, cobertura completa","approval_still_standing":false,"ignored_instructions":[]}
```
````

`action` is `approved`, `commented`, `blocked-ci`, `summary-only`,
`nothing-sent`, `head-moved`, or `error`; `round` is `null` when no review was created; `reason` is a short
Spanish clause.

## What it does differently

| | |
|---|---|
| **Project rules are first-class** | Reads `CLAUDE.md`, `AGENTS.md`, `GEMINI.md`, `CODING_STANDARDS.md` — including the nested ones in every directory the diff touches — plus `.cursor/rules`, `CONTRIBUTING.md`, and `docs/adr`. Rule findings quote the exact text and heading. Missing rule files are reported as a gap, not skipped silently. |
| **Lenses beyond the stack** | Every behavior change gets a logic pass that greps each changed symbol's callers. Runtime changes get a tests pass that names the exact case no test pins, never "add tests". CI, coverage, and shared mocks get a silent-pass check at any size. A diff governed by an OpenSpec change is checked against it: scenarios contradicted, tasks marked done with no work, and behavior nobody asked for. |
| **Adversarial verification** | A second pass tries to refute every candidate and can only confirm, adjust, or discard. It can never add a finding. |
| **Never repeats itself** | On a re-review it finds its own earlier threads, reads what the author replied, and decides from that: fixed, does not apply, or still open. A comment it already made is never made again — not reworded, not at a new line after a rebase. |
| **Deduped against other reviewers** | Collects existing inline threads, PR-level comments, and bot summaries — CodeRabbit, Codacy, Sonar, Copilot, humans — and drops findings already covered. Resolved threads stay closed. A finding dropped onto an **open** thread still counts as a problem: it withholds the approval instead of vanishing. |
| **Every review is a round** | Each publish opens with `Ronda N` and the commit it reviewed, and lists, one line each, what it found, what was resolved since the last round, and what is still pending — so the author knows a review ran even when it adds no comment. Its own threads whose problem is gone get resolved in the same go. |
| **Never blocks a merge** | `REQUEST_CHANGES` is impossible by construction. The default event is `COMMENT`. |
| **Docs-only diffs get approved, not peppered** | A change that alters no behavior — documentation, OpenSpec markdown, a comment-only edit to a code file — gets one `APPROVE` with the notes in its body instead of a wall of inline suggestions. Nothing worth saying means a bare approval, no body. It asks you first, every time. |
| **The summary states the count and the question** | Every run reports how many comments there are by severity, whether the PR can be approved, and asks for the one thing a yes would authorise. |
| **Review policy you own** | A `REVIEW.md` — the same file Claude Code Review reads — sets what to skip, what a severity means, and caps on suggestions. It is read from the base, so a PR cannot relax its own review, and the ledger counts every finding it removed or regraded. |
| **Linters filter noise** | A finding the repository's configured and CI-enforced linter already reports is dropped and counted, not posted. |
| **Visible coverage** | Every pass reports `ran`, `skipped:<reason>`, or `not-run:<reason>`. What was not reviewed is stated. |

## The resumen block

Every run ends with the same three lines, printed before the comment bodies and
repeated at the top of the report:

```
💬 7 comentarios: 1 🔴 critical, 2 🟠 important, 4 🔵 suggestion.
🚫 Se puede aprobar: no — hay 1 critical.
❓ ¿Publico la Ronda 1 con 7 comentarios?
```

```
💬 0 comentarios. Solo documentación, sin notas.
✅ Se puede aprobar: sí.
❓ ¿Apruebo el PR sin comentario?
```

```
💬 0 comentarios.
✅ Se puede aprobar: sí.
❓ ¿Apruebo el PR? No encontré hallazgos en 12 archivos.
```

```
💬 1 comentario: 1 🔵 suggestion.
✅ Se puede aprobar: sí — solo sugerencias, ninguna bloquea.
❓ ¿Apruebo el PR y publico 1 comentario?
```

```
💬 0 comentarios.
⚠️ Se puede aprobar: sí, pero lo apruebas tú — cobertura reducida: security not-run.
❓ ¿Publico el resumen de la Ronda 1? Revisión parcial: security no corrió.
```

The markers are a closed set, one per line:

| | Line 2 — can it be approved | | Line 3 — is anything waiting on you |
|---|---|---|---|
| ✅ | yes, and you can say so now | ❓ | a question; nothing is sent until you answer |
| ⚠️ | yes, but not by this skill | 📭 | nothing to send; the run is closed |
| | | 🤖 | `--auto` only: what was sent, no question |
| 🚫 | no | | |
| 🔒 | already approved at this head | | |
| ❔ | unknown — no PR context | | |

They live in the terminal only. Posted comments carry exactly one emoji, the
severity marker.

The third line is a question whenever something would be sent, and it names
exactly what a yes authorises. When nothing would be sent it says why instead.

A yes to publishing comments is not a yes to approving, and no answer carries
over to the next run. There is no flag to make a run read-only, because every
run already is one until you answer.

**The approval is only offered when the looking actually happened.** On a diff
that changes behavior it requires every routed profile and the verify pass to
have run, with no reduced context. Anything less and the line reads `sí, pero lo
apruebas tú — cobertura reducida`, and the question offers only the round
summary, marked partial.

**Zero comments does not mean zero problems.** If the findings were dropped
because CodeRabbit or a teammate already raised them and those threads are
still open, the problems are unfixed and the approval is withheld:

```
💬 0 comentarios. 4 omitidos por duplicado sobre hilos abiertos.
🚫 Se puede aprobar: no — 4 hallazgos ya están abiertos en hilos de coderabbit (3), @juan (1).
❓ ¿Publico el resumen de la Ronda 2? Quedan 4 pendientes.
```

No new comment goes out in that case: the author is already having that
conversation. The round summary lists the four under `Pendientes`, each linked
to its thread. Dropped onto a *resolved* thread is different — someone decided,
and the approval stays available.

## Rounds

Every review this skill publishes is a round, numbered from the reviews this
account already left on the PR. Nothing is stored locally.

```markdown
Ronda 2 (a1b2c3d). 1 comentario nuevo, 1 importante.

Nuevos:
- `app/models/booking.rb:42` — importante: el monto negativo pasa la validación

Resueltos desde la ronda anterior:
- `app/controllers/trips_controller.rb:30` — N+1 al listar asientos

Pendientes:
- `app/models/seat.rb:77` — race condition al reservar el asiento (https://github.com/…)
```

| Case | What goes out |
|---|---|
| round 1 with findings | `COMMENT`, `Nuevos` only — there is no earlier round to resolve |
| nothing found, nothing pending, nothing resolved | bare `APPROVE`, no body |
| fixes landed, nothing new | `APPROVE` listing `Resueltos`, and our settled threads resolved |
| findings already on an open thread, ours or another reviewer's | summary-only `COMMENT`, those under `Pendientes` |
| reduced coverage | summary-only `COMMENT`, heading marked `revisión parcial` |
| a round already went out at this head, nothing new | nothing |

Empty lists are left out. Severity is written as a word, so the round body stays
within the one-emoji rule for posted text.

## Comment style

Posted comments are telegraphic Spanish: one line for what fails, one line for
the failing input, and a `suggestion` block when the fix replaces a line.
Two lines of prose, ceiling. See [reference/comment-form.md](reference/comment-form.md).

Posted text is independent of the session's conversation style.

## Docs-only diffs

Some pull requests change nothing that runs. Peppering them with inline
suggestions is noise, so they take a different path: one review, `event:
APPROVE`, every note inside the body.

A diff qualifies when **every** changed file is either documentation, or a code
file whose every added and removed line is a comment or a docstring.

| Counts as documentation | Does not, and disqualifies the diff |
|---|---|
| `*.md`, `*.mdx`, `*.rst`, `*.adoc`, `*.txt` | `CLAUDE.md`, `AGENTS.md`, `GEMINI.md`, `CODING_STANDARDS.md`, `REVIEW.md`, `.cursor/rules/*`, `CONTRIBUTING.md`, `docs/adr/**` — rule contracts, not prose |
| `openspec/**`, `docs/**` | `.github/workflows/*.yml`, `Dockerfile`, `Makefile`, `*.sql`, `package.json`, lockfiles, `.env*` |
| `README*`, `CHANGELOG*`, `LICENSE*` | a comment that is a directive: `# rubocop:disable`, `// @ts-ignore`, `# noqa`, build tags |

One file failing both conditions sends the whole diff back to the normal
`COMMENT` review. When the classification is uncertain, it is a behavior change:
an unnecessary comment is cheaper than an approval nobody read.

The approval is never automatic. The body is printed first, it says plainly that
sending it approves the PR, and it waits for an answer to a question that names
the approval. The same head commit is never approved twice.

The prose is still reviewed. A docs-only diff can document an endpoint that does
not exist or leave an OpenSpec task claiming something the code never did; those
become notes in the approval body.

A diff that *does* change behavior can also end in an approval, in two cases.
When the review ran to completion and nothing survived, the approval carries no
body either, and it is offered only with full coverage.

When the only survivors are 🔵 suggestions, they go out **attached** to the
approval, as one review:

```
event: APPROVE
body:  Ronda 1 (a1b2c3d). 1 comentario nuevo, ninguno bloquea el merge. + Nuevos list + ✅ line
comments: the suggestions, anchored on their lines
```

A suggestion is an improvement with a concrete alternative; it never gated the
merge, so it does not gate the approval either. A 🔴 or 🟠 does — the publisher
refuses to approve alongside one, or alongside a finding with no severity marker
at all.

## Re-reviewing a pull request

Run it again on the same PR and it reads its own earlier threads first. Each one
gets a disposition from what the author replied:

| Reply | Disposition | What happens |
|---|---|---|
| anything, or nothing, and the problem is gone | `resuelto-confirmado` | `Resueltos`, thread resolved |
| explains why it does not apply, and the argument holds | `no-aplica-aceptado` | `Resueltos` as `no aplica`, and it keeps holding on later runs |
| thread resolved by anyone | `cerrado` | `Resueltos` |
| claims it is fixed, but the problem is still there | `dice-resuelto-sigue-presente` | `Pendientes` |
| argues it does not apply, but the argument does not hold | `refutado` | `Pendientes`; local report says why |
| asks us something | `pregunta-sin-responder` | `Pendientes`, and an answer can be published |
| nothing, or an acknowledgement with no claim | `sin-atender` | `Pendientes` |

The problem gone from the code settles a thread whatever the reply says — or
with no reply at all: it is `resuelto-confirmado`, listed under `Resueltos`, and
resolved on publish.

Only `pregunta-sin-responder` can produce a reply, and only through the same
gate as a finding: printed first, sent after your go, on that thread. Every
other disposition reaches GitHub only as a line in the round body — no nudges,
no reposts.

Nothing is remembered between runs. Every disposition is re-derived from the PR
itself, so an accepted rebuttal keeps being accepted without any local state.

A rebase that moves every line does not cause reposts: an already-posted comment
is matched by path and opening text, never by line number. The opening text is
the first two lines of prose, so two violations of one quoted rule in one file
stay distinct.

## Publishing, and checking first with `--dry-run`

Nothing reaches a pull request without two gates: the skill prints the exact
comment bodies and waits for your answer (under `--auto`, its verdict answers),
and the publisher itself can be run without sending anything.

`--dry-run` belongs to the publisher. The skill needs no such flag: it asks
before every write, so a run that is never answered sends nothing.

```bash
# 1. See the payload. No network write, no review created.
python3 scripts/post_review.py --repo owner/name --pr 341 \
  --findings findings.json --dry-run

# 2. Same command without the flag publishes it.
python3 scripts/post_review.py --repo owner/name --pr 341 \
  --findings findings.json
```

`--dry-run` still reads the PR — it fetches the diff and the existing comments —
so it reports the real outcome rather than a guess:

```
post_review: dry run. Payload that would be sent:
{
  "event": "COMMENT",
  "body": "Ronda 2 (a1b2c3d). 3 comentarios nuevos, 1 importante.\n\nNuevos:\n- …\n\n**Para aprobar falta:**\n- …",
  "comments": [
    { "path": "app/models/user.rb", "line": 11, "side": "RIGHT", "body": "🟠 ..." }
  ]
}
post_review: round=2 inline=1 degraded=2 replies=0 resolve=0 already-posted=1
```

Read that last line before publishing:

| Counter | Meaning |
|---|---|
| `inline` | anchored to a line inside a diff hunk |
| `degraded` | the target is not in the diff, so it moves into the review body instead of being dropped |
| `round` | the round number in the body; `-` when no review is created |
| `replies` | answers posted on our own earlier threads |
| `resolve` | our own open threads that will be resolved; others are refused |
| `already-posted` | same path and opening text already on the PR, skipped so neither a retry nor a re-review can duplicate. The line number is not part of the match, so code that moved is still recognised |

A high `degraded` count usually means the findings point at context the diff did
not change — worth rechecking the line numbers before sending.

Without `--approve`, `event` is `COMMENT`. The script has no code path that
produces `REQUEST_CHANGES` at all.

### Approving a docs-only diff

```bash
python3 scripts/post_review.py --repo owner/name --pr 402 \
  --approve --notes notes.json --dry-run   # inspect first
python3 scripts/post_review.py --repo owner/name --pr 402 \
  --approve --notes notes.json             # then approve
```

`notes.json` is a JSON array of already-formatted one-line strings:

```json
[
  "🔵 `openspec/specs/pagos.md` — el endpoint `POST /refunds` no existe en el código.",
  "🔵 `README.md` — el badge apunta al repo anterior."
]
```

Omit `--notes` to approve with no body at all, as long as nothing was resolved
since the previous round. A docs-only diff with nothing wrong in it gets an
approval and silence — a comment announcing that there is nothing to comment is
still noise on the pull request.

`--approve` also takes `--findings`, for the case where only suggestions
survived:

```bash
python3 scripts/post_review.py --repo owner/name --pr 206 \
  --approve --findings findings.json
```

It refuses a finding whose body opens with 🔴 or 🟠, and one with no severity
marker at all, and a `summary.json` with `pendientes` or `parcial` — an approval
never goes out next to something that contradicts it. `--findings` and `--notes`
are separate runs. `--replies` rides along; the answer goes out before the
approval. The approval pins the head commit it approved, and the script refuses
to approve that same commit twice.

### `findings.json`

```json
[
  {
    "path": "app/models/user.rb",
    "line": 11,
    "side": "RIGHT",
    "body": "🟠 `user` puede ser nil — `find_by` devuelve nil y `.email` levanta NoMethodError.\n\n```suggestion\n    return unless user\n```"
  }
]
```

`side` defaults to `RIGHT`. Omit `line` for a finding with no single-line
anchor; it goes to the review body. `body` should already be formatted by
[reference/comment-form.md](reference/comment-form.md). An optional `summary`
is the one-line gist listed under `Nuevos`; it defaults to the body's first
line.

### `replies.json`

```json
[
  {
    "in_reply_to": 123456789,
    "body": "El retry viene del webhook de Stripe, no del cliente."
  }
]
```

`in_reply_to` is the id of the comment being answered; the reply lands on that
thread. Pass it with `--replies`, alone or together with `--findings`. A reply
whose text is already on the thread is skipped.

### `summary.json` and `resolve.json`

```json
{
  "resueltos": ["`app/controllers/trips_controller.rb:30` — N+1 al listar asientos"],
  "pendientes": ["`app/models/seat.rb:77` — race condition al reservar el asiento (https://github.com/…)"],
  "parcial": "security no corrió"
}
```

Every key is optional. `resolve.json` is an array of review-thread node ids
(`PRRT_…`). The publisher resolves only open threads this account opened with a
severity marker, after the review is published.

## Layout

```
review-changes/
├── SKILL.md                      # process and output contract
├── AUTOREVIEW.md                 # optional self-review flow for a coding agent
├── reference/
│   ├── project-rules.md          # rule discovery and precedence
│   ├── verify.md                 # adversarial pass, discards only
│   ├── docs-only.md              # diffs that change no behavior, and the approve flow
│   ├── prior-reviews.md          # our own earlier threads, and what the author replied
│   ├── existing-comments.md      # dedupe against other reviewers
│   ├── comment-form.md           # shape of posted text
│   ├── local-mode.md             # --local: the report file an agent applies
│   ├── correctness.md            # logic errors and broken callers, every behavior diff
│   ├── tests.md                  # behavior no test pins, tests weakened by the diff
│   ├── gates.md                  # CI, coverage, and mocks that go green while broken
│   ├── spec.md                   # diff against its OpenSpec change, both directions
│   ├── migrations.md             # persistence safety and necessity
│   ├── backend.md                # server correctness and contracts
│   ├── frontend.md               # client state, a11y, weight
│   └── security.md               # authz, injection, secrets
├── scripts/post_review.py        # deterministic publisher; pr, diff, threads reads
├── tests/test_post_review.py     # 44 tests over the publisher, gh stubbed
├── evals/evals.json              # 71 scenarios
└── agents/openai.yaml            # host adapter
```

## Tests

The publisher has 44 tests. No network, no dependencies, no test runner:

```bash
python3 skills/review-changes/tests/test_post_review.py
```

They stub `gh`, so nothing reaches GitHub. They cover the two guarantees that
are expensive to get wrong — a comment is never posted twice, and the same head
commit is never approved twice — plus round numbering, thread resolution, the
flag combinations the publisher refuses, and the exit codes and printed lines
an unattended `--auto` run acts on, and the GraphQL → CCR → REST fallback for
review threads.

`evals/evals.json` is a different thing: 71 declarative scenarios describing what
the skill should do. The repository has no eval runner, so they are read, not
executed.

## Requirements

- `git`
- `python3` for the publisher — no `jq` needed
- `gh` 2.40+, authenticated, for pull-request features

Without `gh` the skill reviews the local diff and reports reduced context.
Publishing and deduplication are then recorded as `not-run:no-pr-context`.

### Claude Code cloud sessions

Cloud sessions (routines) refuse GitHub GraphQL with a 403. The skill reads
every pull-request detail through the publisher's REST-based `pr`, `diff`, and
`threads` commands, so the same run works locally and in the cloud. Review
threads come from GraphQL when it answers, from the session's CCR route
(`ccr/review_threads`, resolved through `ccr/comments/<id>/resolve`) when it is
refused, and from plain REST comments, with resolution state unknown, when
neither is available.

Lists are paged by hand (`per_page=100&page=N`), never with `gh api
--paginate`: its next-page links name the repository by numeric id, and the
cloud proxy refuses those from page 2 on.

## Scope

One target per run: one PR, one branch comparison, or one working tree. No
monorepo submodule walking, no PR stacks, no remediation plans. It resolves and
answers only its own threads; it never resolves or opens a discussion on someone
else's. It stacks with other review tools by adding its own section rather
than replacing theirs.
