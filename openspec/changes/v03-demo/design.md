# Design: Dale v0.3 "Probalo vos"

v0.3 turns the v0.2 loopback host into a public demo that is safe to link from a CV. It adds a demo mode, a turn deadline, visitor customers, limits, a spend cap, a kill switch, transcripts, a nightly reset, packaging and a release gate. The brain changes only for the deadline. Sources: `proposal.md`, `decision-log.md` (D1-D20 binding, D14 pending), `exploration.md`, the delta specs (`web-channel` W5/W8/W11/W14/W17/W19, `verified-order` R9, `demo-operations` O1-O11, `release-gate` G1-G9), and the v0.2 design (D11-D25, still in force). Facts below were re-read in the code at `f4dfa20`.

**Numbering.** Design decisions use the prefix `DD` and continue the design series (v0.1 D1-D10, v0.2 D11-D25), so they start at DD26. The decision log's `D1`-`D19` are cited as "log D4" and so on, so neither series is mistaken for the other.

**Hosting note (2026-12-08, log D194-D213).** The demo moves to a Render free web service and a Supabase free Postgres. Text below that describes the VPS, Compose, Caddy, the server deploy script or root-only files is kept as history and marked; §9 and §15 hold the current plan.

**Size note.** This artifact is larger than the skill's 800-word budget. It follows the project's own convention (the v0.2 design) because the caller asked for every area below.

## 1. Decisions

| # | Decision | Options considered (tradeoff) | Choice and rationale |
|---|---|---|---|
| DD26 | Where demo code lives | **a)** A new `dale.apps.demo` package (SQL, CLI, reset, prices, settings), a new sibling module `dale.apps.web_demo` (demo wiring for the web host), and small channel pieces in `dale.channels.web`. `src/dale/apps/web.py` stays a module and gains only a mode switch. **b)** Turn `apps/web.py` into a package: `check_pr_size.py:74` diffs with `--no-renames`, so the move alone counts about 500 lines. **c)** A new top-level hexagon `dale.demo` (more layers for code that is composition and SQL) | **a.** Matches the proposal ("demo controls live in `dale.apps` and `dale.channels.web`"). Every in-memory piece (caps, TTL, cookie, client IP) stays in the channel, and every persistent piece stays in `apps.demo`. `apps.web_demo` adapts one to the other, because the channel never imports `apps` (contract 11). Contract 9 already forbids `apps.web_demo` from importing FastAPI, Starlette or uvicorn, since only `dale.apps.web` and `dale.apps.web.**` are exempt, and it needs none of them |
| DD27 | Spend accounting per attempt (log D19) | **a)** An `AttemptGate` port in `brain.application.model_port`, called by the adapter around each attempt. **b)** A `BudgetedModel` wrapper around `ModelPort` (the proposal's sketch). It sees one call per turn step, not the adapter's retries, so it cannot count every attempt (log D15) | **a.** The adapter stays the only owner of the retry loop. The gate reads the control state and reserves the worst case before each attempt, then settles after it. `None` means no accounting (local mode, evals), so `RecordingModel` and the replay code are untouched |
| DD28 | Deadline transport | **a)** `ModelRequest.deadline: Deadline \| None`, declared `compare=False, repr=False`, default `None`. **b)** A new `complete(request, deadline)` signature (every fake, `ReplayModel` and `RecordingModel` would change). **c)** A thread-local (hidden) | **a.** `request_params`, `fingerprint` and `messages_digest` never read it (`anthropic_model.py:22-32`, `evals/harness/model.py:127-153`). Existing constructors and equality checks keep working |
| DD29 | Retry loop | **a)** SDK `max_retries=0` and our own loop: at most 3 attempts. Each attempt's timeout is `min(60, time left)`. Retry on 408/409/429/5xx and on connection or timeout errors, and follow `x-should-retry` the way the SDK does. Wait for `retry-after-ms` or `retry-after` when present, else 0.5, 1 s, but only when the wait fits in the time left. An attempt needs at least 1 s left (log D18). `sleep` and `monotonic` are injected. **b)** Keep the SDK retries (it honors any `retry-after`, so the wait is unbounded: B6) | **a.** It is deterministic with a fake clock. With no deadline (`None`), a `retry-after` wait is capped at 30 s, so even an unconfigured caller is bounded. *Note 2026-11-30 (log D27): only `sleep` is injected; the time left is read from the deadline's own clock.* |
| DD30 | Statement timeout | **a)** Engine options `-c statement_timeout=5000 -c lock_timeout=3000 -c idle_in_transaction_session_timeout=10000` (30000 as built: 2026-11-30, log D31), plus the existing `connect_timeout=3` (`web.py:202`), in one shared `app_engine(url)` in `apps.compose`. The web host and the terminal both use it (`terminal.py:63` calls `sa.create_engine(url)` today). **b)** `ALTER ROLE dale_app SET ...` in `db/roles.sql` | **a.** Production also runs `db/roles.sql` (through `deploy/db/init.sh`, §9), so a role setting would reach it too. Still, a role setting would also bind the CLI and `reseed`, and would not exist on a database whose roles were created another way. The engine options travel with the code and are checked by an integration test (`SHOW statement_timeout`). The `roles.sql` header is updated: no passwords in the file; dev and CI trust local connections; production's `init.sh` sets passwords from a root-only file. *Note 2026-12-08 (log D201, D203): production is a Supabase project reached through its session pooler, which may refuse startup options; if gate 17.6a shows that, slice H3 sets the same three values with `SET` on each new connection. `init.sh` is replaced by the bootstrap script of slice H2.* |
| DD31 | Visitor customer port | **a)** A separate `VisitorCustomers` protocol in `erp_sim.public`, implemented by `SqlVisitorCustomers`. **b)** Add the method to `ErpFacade` (the brain's `Tools` would gain a write path it must never have) | **a.** Least privilege: only `apps.web_demo` holds it. The code is `V-` plus 10 random hex digits, retried once on a unique conflict. The visitor copies the template's zone and name and gets a random UUID. `reseed` removes it (its deletes are scoped by company, `seed/__init__.py:22-24`) |
| DD32 | Reset location | **a)** In process: a scheduler thread in the web host pauses (reason `reset`), drains through the registry's in-flight counter, ends every conversation (leaving tombstones that answer `demo_reset`), reseeds and resumes. **b)** A host timer that restarts the container (no `demo_reset` code, and `status` cannot see the drain). **c)** An external CLI (it cannot see in-memory in-flight work) | **a.** It is the only option that meets O11 literally (`demo_reset` until restart). A reset missed at 04:00 runs at the first tick after start, when there are no conversations. The `reset` CLI command only sets `reset_requested_at`, which the scheduler polls. The drain bound is a setting with a 240 s default and a startup formula (§6, log D23). *Note 2026-12-08 (log D207): on Render the instance sleeps after 15 idle minutes; the first tick after a wake runs an overdue reset by this same rule, so no cron is needed.* |
| DD33 | Control row and reasons | One row (`id = 1`) with `paused`, `reason ∈ {initial, operator, reset, deploy}` and the last reset result. The migration seeds it as `paused, initial`. Pausing for a reset or a deploy is conditional (`WHERE NOT paused`), but a deploy pause also takes over a `reset` pause and requests the reset again (log D158). The matching resume runs only `WHERE reason = <own>`; a deploy resume with a reset pending hands the pause to `reset` instead (log D172) | A fresh database starts paused. A reset or deploy never resumes an operator's pause (S11.5). A failed drain or reseed leaves the row paused (log D15) |
| DD34 | Session (log D18) | **a)** Cookie `__Host-dale_session`: 32 random bytes in base64url, `HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age=86400`. Only `POST /v1/conversations` (read-only) with no valid cookie sets a new one; a page, static or other `GET` never does, so a cross-site top-level arrival (the CV link, where `SameSite=Strict` sends no cookie) cannot overwrite a live session (log D24); any other request with no valid session gets `conversation_not_found`. The stored subject is HMAC-SHA256(secret, `"session\|" + token`). There is no session table. **b)** A signed stateless token (adds nothing: clearing the cookie gets a new one anyway). **c)** A session table (stores more than O2 needs) | **a.** Notice acceptance travels in the create command (O7) and is stored with the transcript, so nothing else needs a session row |
| DD35 | CSRF (amends ADR 0005) | SameSite=Strict, plus the guard's existing *required* allow-listed `Origin` on every non-GET request (`guard.py:104-108`), plus JSON only (a cross-site JSON POST needs a preflight, and the host sends no CORS headers). No GET changes state | No token: every cross-site path is closed by at least two independent checks. ADR 0010 records it |
| DD36 | Client IP | **a)** A pure function in the channel. Only when the peer is `127.0.0.1` or `::1`, take the **last** element of the last `X-Forwarded-For` field (the one Caddy appended). Validate it with `ipaddress`. Any other peer: use the peer and ignore the header. In demo mode, a loopback peer with no usable value gets `invalid_request` before any handler runs. uvicorn keeps `proxy_headers=False`. **b)** uvicorn's `ProxyHeadersMiddleware` (its algorithm depends on the version, and it rewrites `scope["client"]` for every route) | **a.** Explicit and testable (S8.5-S8.7), and the `server_config` pin is unchanged. Local mode never reads the header (S8.10). *Note 2026-12-08 (log D204): behind Render the peer is Render's proxy and `X-Forwarded-For` is client-controlled, so demo mode gains `DALE_DEMO_CLIENT_IP_HEADER` (`CF-Connecting-IP` or `True-Client-IP`): when set, the address is that header, exactly once and parsed whole, else `invalid_request`; unset, this rule holds (slice H1).* |
| DD37 | Limits store | **a)** Conditional counters in `demo.counter(day, kind, subject)`: `INSERT ... ON CONFLICT DO UPDATE ... WHERE count < :limit RETURNING`. No row returned means `rate_limited`. A create's two counters (session and IP) run in **one transaction**: if either refuses, the transaction rolls back, so neither slot is consumed. The IP subject is HMAC(HMAC(secret, `"ip\|" + day`), ip), so the key rotates every day. In-memory caps (live conversations, concurrent turns, turns per conversation, TTL) stay in the registry. **b)** Everything in memory (O3 allows it, but the IP daily limit would reset on every deploy) | **a.** Counting runs last (§4 step 8), so a busy or invalid request never consumes a turn (O3). A store error is `demo_paused` (fail closed). *Note 2026-11-30 (log D99): the key is the session secret, the IP bucket is an IPv4 address whole or an IPv6 /64, and the kinds are `session_conversations`, `ip_conversations` and `ip_turns`.* |
| DD38 | Spend ledger arithmetic | Integer micro-USD. Per-attempt reservation: `ceil(prompt_bound × max(input, cache_write_5m) + max_tokens × output)` at the tier the bound selects, where `prompt_bound` is the UTF-8 byte count of canonical JSON(system, tools, messages) plus 2,000 framing tokens. Atomic reserve on `demo.spend_day`. Settle the actual cost from usage (`evals/harness/pricing.py:80-88` formula), or at the reservation when usage is unknown (O4, log D15). A crash between reserve and settle keeps the reservation. **Reference request** (§4 step 6): the system blocks, the tool schemas and one 2,000-character customer message, with `max_tokens` of output, which is the smallest request a turn can make | A token encodes at least one byte, so bytes bound input tokens (an assumption, checked empirically in §10). Reserving at the higher of the input and cache-write prices covers every cache split. The reference request answers `demo_paused` only when no turn could even start |
| DD39 | Runtime price table | `dale.apps.demo.prices.PRICES`: Decimal values per model, with `threshold` and `retrieved`. A unit test loads `evals/pricing.toml` through `evals.harness.pricing.load_pricing` and asserts equal tiers, threshold and `retrieved` for every model, and the same model set. The release check repeats the comparison (G4 S4.6) | `dale` never imports `evals` (contracts unchanged). Tests and scripts may import both |
| DD40 | Transcripts | Write-through rows in `demo.transcript` (one per conversation) and `demo.transcript_event` (seq, kind, jsonb body). The bodies are the WebEvent JSON already sent, plus `customer_text`, `usage` (per call, with cost) and `error`. A write failure is logged, counted in memory, published by the heartbeat, and never changes the reply (O9) | One serializer for page and transcript. Usage comes from `TurnResult.usage`, which `ComposedBackend` already returns (`web.py:168-170`) |
| DD41 | Privacy page | `apps/web/public/privacidad/index.html` (static, with `{{contact}}` and `{{retention_days}}` placeholders and its own CSS file). A **new** `PageFiles(StaticFiles)` subclass in `channels/web/page.py` serves it pre-rendered at `/privacidad` and `/privacidad/`, with the contact HTML-escaped and no redirect. `build_api` mounts `PageFiles` instead of plain `StaticFiles` (`app.py:92`) | It is page content, not an API route (W2 unchanged). The contact comes from settings (O8). No JS and no inline style, so the CSP holds |
| DD42 | Demo discovery by the page | `GET /v1/contract` gains an additive `demo: {notice_version, retention_days} \| null`. A generated `contracts/v1/notice.json` holds the notice version that the page's banner text belongs to. It joins `EXCLUDED_FILES` in `check_pr_size.py:27`, with a test, as `components.json` did | The page shows the banner and the accept step only in demo mode (W19). A Python test pins equality of the generated file and the constant |
| DD43 | Registry port | `channels/web/conversations.py` changes. The `ConversationRegistry` port becomes `create(visitor: Visitor \| None = None) -> WebConversation \| Code` and `using(conversation_id, visitor: Visitor \| None = None)`, a context manager that yields `WebConversation \| Code`. `InMemoryRegistry` ignores `visitor` (always `None` in local mode). Its `using` is `get()` plus `conversation_not_found`, and its retire-on-create rule (B65) is unchanged. A new `DemoRegistry` in `channels/web/registry.py` implements caps, TTL, ownership, in-flight counting and tombstones | The default `None` arguments keep every v0.2 test call valid (S17.6). The port change, `InMemoryRegistry` and the `routes.py` callers land in one slice, so the `types` job never sees a half change |
| DD44 | Packaging | A multi-stage image (page build on Node 24.22.2, then `uv sync --locked --no-dev`, then a slim Python 3.13 runtime as non-root, all pinned by digest). Compose runs the app on `network_mode: host` and Postgres on a bridge published only on `127.0.0.1:5432`. Caddy runs on the host | Keeps W1 and ADR 0005's loopback bind. Postgres never listens on a public interface. *Superseded 2026-12-08 (log D194, D199, D212): the image stays; Compose and Caddy go. On Render, demo mode binds `0.0.0.0` through `DALE_WEB_BIND`, and Postgres is Supabase's, reached over TLS through its session pooler* |
| DD45 | Release and deploy | `ci.yml` gains `workflow_call`. `release.yml` runs on tags: on-main check, then CI, then `scripts/check_release.py`, then image build, scan and push, then a GitHub Release whose body records the digest. The owner's `deploy/deploy.sh` reads that digest with `gh` and runs one fixed server command over the owner's own SSH | No key and no SSH credential in CI (log D1-D3, G7). Pulling by digest makes the image immutable (G8 S8.5). *Note 2026-12-08 (log D198, D211): the release half is unchanged; the deploy half becomes the owner's Render deploy hook with the digest, from their machine, with no SSH* |
| DD46 | Additive migrations | Revisions from 0006 on may only add. A unit test rejects `DROP`, `RENAME`, `ALTER ... TYPE` and `SET NOT NULL` in their DDL | The previous image keeps working against the new schema (G8, log D15), so a rollback never needs a downgrade |

## 2. Module layout and import contracts

```
src/dale/brain/application/deadline.py      (new) Deadline(at, monotonic): remaining(), expired()
src/dale/brain/application/model_port.py    + ModelRequest.deadline, DeadlineExceededError, AttemptGate, AttemptTicket
src/dale/brain/application/take_turn.py     + turn_seconds, monotonic; check before each call; TURN_DEADLINE_EXCEEDED
src/dale/brain/infrastructure/anthropic_model.py   max_retries=0, own loop, optional gate, injected sleep
src/dale/shared/errors.py                   + TURN_DEADLINE_EXCEEDED (status 504, log D18; message)
src/dale/erp_sim/public.py                  + VisitorCustomers protocol
src/dale/erp_sim/application/visitors.py    (new) create_visitor(slug, template, data, ids)
src/dale/erp_sim/infrastructure/{facade.py, repositories.py}   + SqlVisitorCustomers, the insert
src/dale/channels/web/{client.py, session.py, demo.py, registry.py, page.py}   (new)
src/dale/channels/web/{conversations.py, errors.py, contract.py, routes.py, app.py, guard.py, schema_gen.py}  (modified)
src/dale/apps/compose.py                    + app_engine(), turn_deadline(env), turn_seconds passed to TakeTurn
src/dale/apps/web.py                        (stays a module) + DALE_WEB_MODE, DALE_WEB_PAGE_DIR, app_engine, demo hand-off
src/dale/apps/web_demo.py                   (new) visitor backends, policy and transcript adapters, scheduler start
src/dale/apps/demo/{__init__, settings, prices, tables, control, ledger, counters, transcripts, reset, status, cli, __main__}.py  (new)
migrations/versions/0006_demo_schema.py; migrations/env.py (+ demo metadata and schema); db/roles.sql (header only)
```

There are 15 contracts today. Contract 4 changes and the other 14 stay as they are. Two new contracts make 17 in total. All three changes land in slice 4, which also creates the `dale.apps.demo` package (import-linter fails on a module that does not exist).

| # | Contract change |
|---|---|
| 4 | `forbidden_modules` gains `dale.apps.demo`: the verifier stays independent of demo code |
| 13 (new) | `forbidden`: `dale.apps.demo` → `dale.channels`, `dale.apps.web`, `dale.apps.web_demo`. The CLI and the reset never load the web stack; channel codes are mapped in `apps.web_demo` |
| 14 (new) | `forbidden`: `dale.brain`, `dale.erp_sim` → `dale.apps` (no contract forbids it today). The gate and the deadline enter the brain only through its own ports |
| 15 (new, slice 6a, log D49) | `forbidden`: `dale` → `evals`. The runtime price table lives inside `dale` (DD39); 18 contracts from slice 6a |

## 3. Turn deadline (R9)

- `TakeTurn(..., turn_seconds: float | None, monotonic=time.monotonic)`. Each `__call__` builds `Deadline.after(turn_seconds)` and puts it in every `ModelRequest`. Before each model call, an expired deadline returns `_failed(TURN_DEADLINE_EXCEEDED, ...)`, which keeps the completed exchanges (v0.1 B75). `DeadlineExceededError` (a subclass of `ModelUnavailableError`) is caught before its parent, so `RecordingModel`'s `except ModelUnavailableError` still marks a failed run.
- Adapter: before each attempt, if `remaining < 1 s`, it raises `DeadlineExceededError` (nothing is sent and nothing is reserved). Otherwise: `gate.admit(request)`, then `with_options(timeout=min(60, remaining), max_retries=0)`, then `gate.settle(ticket, usage | None)` in `finally`. A retryable failure waits only when `wait < remaining - 1`. Otherwise it raises `DeadlineExceededError` if time ran out, or `ModelUnavailableError` once the 3 attempts are used (S9.4-S9.6).
- The bound is honest about httpx: `timeout` bounds each I/O phase, not the total. A non-streamed reply arrives in one piece, so in practice the read phase is the whole wait. This is a residual risk (§13).
- Startup: `turn_deadline(env)` reads `DALE_TURN_DEADLINE_SECONDS` (default 90) and exits 2 unless the value is greater than `verifier_runner.TIMEOUT_SECONDS` (30), on the terminal and on the web (S9.11).
- Unchanged: settings, system blocks, tools and messages. The fingerprint pin holds, and every committed Haiku and Sonnet recording must replay as it is (S9.9). D17's "no request timeout" stays (Caddy and uvicorn set none). The page's no-abort comment and the B61 pins are restated: the server now bounds a turn at the deadline plus one tool round (statement timeout) plus the 30 s verifier.

## 4. Web channel in demo mode

**Request order.** Each step rejects with the envelope and executes nothing further. Anything a step acquired is released when a later step rejects.

| Step | Where | Check |
|---|---|---|
| 1 | guard (unchanged) | Host, Origin, JSON, body cap |
| 2 | guard, demo only | Client IP (DD36). None usable → `invalid_request` |
| 3 | session layer, demo only | Parse the cookie. Only `POST /v1/conversations` (read-only) with no valid cookie issues one (`Set-Cookie` on the response, DD34); every other route only reads it |
| 4 | create route | Demo mode parses the body as `StartConversation{notice_version: int \| None = None}` (strict, additive command). An absent field or another version → `notice_not_accepted`, so `{}` answers `notice_not_accepted`, not 422. An unknown field → `invalid_request` (S14.2). Local mode keeps ignoring the body (`routes.py:51-52`). This step reads no state, so the smoke check works while paused |
| 5 | registry `using` | Id bound to this session, else `conversation_not_found` (O2, and the TTL). A tombstone left by a reset → `demo_reset` |
| 6 | policy port | Control readable and not paused, registry not draining, scheduler thread alive, and today's spend leaves room for the reference request (DD38). Any failure → `demo_paused`. A request that arrives during a reset drain gets `demo_paused` (S11.2). The answer may be up to 1 s old, presses and the start of turns included (log D93, D98) |
| 7 | registry (memory) | Create: live cap 10 → `demo_busy`. Turn: 20 turns per conversation reached → `rate_limited`, then the 4-turn semaphore (non-blocking) → `demo_busy`, then the conversation lock → `conversation_busy`. *Note 2026-11-30 (log D78): the conversation lock is taken first, so a locked conversation at its limit answers `conversation_busy`.* |
| 8 | policy port (DB, last) | Create: the session-per-day and IP-per-day counters in one transaction (DD37) → `rate_limited`. Turn: IP 60 per day → `rate_limited`. A store error → `demo_paused`. Only after this step passes does the conversation's turn count increase |
| 9 | backend | Create: visitor customer, then `compose`. A failure gives its catalog code, with no fallback (S14.5), and keeps the counted slot (fail closed). Turn or press as in v0.2 |

- **Presses** run steps 1-3, 5 and 6 (O5). They take no turn token and are bounded by the live cap, at most 10 × (1 press + 1 waiter) threads (2026-11-30, log D111: a conversation takes at most 20 presses, refused in the registry). With the 4 turns, the host stays well under anyio's 40 tokens.
- **`DemoRegistry`** keeps `{id: (conversation, owner_hash, last_seen, in_flight)}` and one in-flight counter, under one mutex with a `Condition`.
  - Every request runs inside `using(id, visitor)`, which increments the counter on entry and decrements it in `finally`. Admission and the drain flag share the mutex, so no request can slip in between them.
  - A new conversation from the same session ends that session's earlier one, which then gets `conversation_not_found`.
  - The TTL sweep runs on every create and on every scheduler tick, and skips entries with work in flight (S17.5).
  - Drain API: `begin_drain()`, `wait_idle(timeout) -> bool`, `end_all()` (its tombstones answer `demo_reset`) and `reopen()`. Tombstones are kept until restart, at most 10,000.
- **Conversation reference.** The page shows the conversation id it already holds, `ResponseEnvelope.conversation_id` (the `WebConversation` id). The transcripts store that same id as `conversation_ref`, and `purge --conversation` takes it (O9 S9.6).
- **New codes** (W11; statuses fixed): `rate_limited` 429, `demo_paused` 503, `demo_busy` 503, `demo_reset` 410, `notice_not_accepted` 403. `ErrorCode.TURN_DEADLINE_EXCEEDED` answers 504 (log D18). All are additive to contract v1. The schemas, TS types and `notice.json` are regenerated; these are generated files, excluded from the size count (DD42).
- **Refusals mid-turn.** A refusal by the gate ends the turn as `model_unavailable`, and the next request gets `demo_paused` at step 6 (log D15).
- **No other visitor's data (W11 S11.5).** Every refusal carries only its code and fixed message. The envelope has no field for counts, limits, sessions or IPs, and a test asserts the `rate_limited` body.

## 5. `demo` schema (migration 0006)

| Table | Columns (key first) | `dale_app` grants |
|---|---|---|
| `control` | `id smallint` (CHECK = 1), `paused`, `reason`, `changed_at`, `reset_requested_at`, `last_reset_at`, `last_reset_result` | SELECT, UPDATE |
| `host_status` | `id` (= 1), `live`, `in_flight`, `transcript_failures`, `reset_failures`, `started_at`, `updated_at` | SELECT, INSERT, UPDATE |
| `spend_day` | `day date`, `committed_micros bigint ≥ 0` | SELECT, INSERT, UPDATE |
| `spend_request` | `id uuid`, `day`, `model`, `reserved_micros`, `cost_micros` (null until settled), four token counts (null when unknown), `outcome`, `created_at`, `settled_at` | SELECT, INSERT, UPDATE |
| `counter` | `(day, kind, subject bytea)`, `count` | SELECT, INSERT, UPDATE, DELETE |
| `transcript` | `conversation_ref uuid`, `session_hash bytea`, `notice_version`, `brain_conversation_id`, `started_at` | SELECT, INSERT, DELETE |
| `transcript_event` | `(conversation_ref, seq)`, `kind` (CHECK set), `body jsonb`, `at`. FK to `transcript`, ON DELETE CASCADE | SELECT, INSERT, DELETE |

- `dale_owner` creates and owns the schema. `REVOKE ALL ON SCHEMA demo FROM PUBLIC`. Only `dale_app` gets `USAGE`. There are no default privileges, so a future table gets nothing until it is granted.
- `dale_verifier` gets nothing: no `USAGE`, checked by an integration test. The verifier's SQL, run scope and process are untouched (R11). Visitor customers are ordinary `erp.customer` rows.
- Spend rows are never purged: they hold no personal data, and the monthly figure needs them.
- `migrations/env.py` adds `"demo"` to `SCHEMAS` and `dale.apps.demo.tables.METADATA` to the targets, so CI's `alembic check` covers the new tables.

**Fail-closed reads.** These give `demo_paused` or an unsent request: the control row is unreadable; `spend_day` cannot be read or reserved; a counter transaction fails; the scheduler thread is dead. These make the host refuse to start (exit 2): the price table has no entry for the model; the template customer is missing; a demo setting is missing or invalid; `retention_days` differs from `NOTICE.retention_days`; the drain bound does not satisfy the §6 formula; the scheduler thread does not start. A heartbeat or transcript write that fails is only logged and counted.

## 6. Scheduler and nightly reset (O9, O11)

**Tick.** The scheduler ticks every 30 s:
- writes the heartbeat (`host_status`);
- runs the TTL sweep;
- once per Buenos Aires day, runs `purge_expired` (transcripts older than retention, counters older than 2 days) as its own step, so a failed or skipped reset never skips it (O9 "at least nightly").

Each tick catches its own exceptions. If the thread dies anyway, step 6 answers `demo_paused`, and `status` reports a heartbeat older than 2 minutes as "host not reporting".

**When a reset is due.** At 04:00 America/Argentina/Buenos_Aires, when `last_reset_at` is before today's 04:00, or whenever `reset_requested_at` is set.

*Note 2026-12-08 (log D207): on Render free the instance sleeps after 15 idle minutes and nothing ticks. A wake starts a new process, whose first tick finds `last_reset_at` before the most recent 04:00 and runs the reset with no conversation live, and the first tick of a new Buenos Aires day runs the purge; a `reset` request waits for the next wake. This is the rule as built, so nothing changes in code. Two effects: the visitor who wakes the demo after 04:00 may get `demo_paused` while the reseed runs, and `status` reads a heartbeat older than 2 minutes (exit 4) while the instance sleeps, so the runbook requests `/health` before `status`.*

**Reset steps:**
1. `UPDATE control SET paused, reason='reset' WHERE NOT paused`, and remember whether the reset owns the pause. If this write fails, abort the reset with nothing changed: log it, increment `reset_failures`, and retry no sooner than 5 minutes later.
2. `registry.begin_drain()`, then `wait_idle(drain_bound)`. The default bound is 240 s (a setting), and startup requires it to exceed max(turn deadline + 5 s statement round + 30 s verifier, `PRESS_WAIT` 60 s + 30 s verifier) + 30 s margin (log D23, S11.7). A reply that trickles in has no hard upper bound, because the httpx read timeout applies per chunk: that is a residual risk, and a drain timeout leaves the demo paused (fail closed). Requests meanwhile get `demo_paused`. On timeout: record `last_reset_result='drain_timeout'`, keep the pause, call `reopen()` so that ids stay valid, and stop (S11.3).
3. `end_all()`: the old ids get `demo_reset`.
4. `reseed(engine)`, then `reset_brain(engine, company_id)`. On any exception: record `reseed_failed` and keep the pause (S11.4).
5. `reopen()`, then `UPDATE ... SET paused=false WHERE reason='reset'` (only if step 1 owned the pause), then record `ok`.

The reseed runs only after the drain reports zero in flight and every conversation has ended. That ordering is an invariant, tested with threads and a fake clock (S11.2).

## 7. Transcripts, export, purge

- **What is written** per conversation: the head row at create; `customer_text` before the turn; after the reply, the response events in seq order, one `usage` row per call (tokens and cost) and `error` (the code).
- **What is never written**: an IP, user agent, raw token, cookie or headers (S9.2). Log lines never hold customer text (`routes.py:93-95` already follows this).
- **The CLI** runs as `docker compose run --rm app python -m dale.apps.demo <command>` in scripts (this works whether or not the app is up), or with `exec` interactively:

| Command | Behavior |
|---|---|
| `pause [--reason operator\|deploy]` | Idempotent; exits non-zero when the write fails |
| `resume [--if-reason R]` | Idempotent; exits non-zero when the write fails |
| `status` | The O6 fields, from `control`, `host_status`, `spend_*`, `counter` sums and `transcript_event` errors in the last 24 h; heartbeat age; `transcript_failures`; `reset_failures` |
| `reset` | Sets `reset_requested_at`; the scheduler runs the reset |
| `purge --conversation <ref>` | Deletes that conversation's rows only |
| `purge --expired` | Deletes transcripts older than retention |
| `export --since D --only-failures --out DIR` (deferred 2026-11-28, log D109: not built) | Writes `DIR/dale-export-<date>.jsonl` with mode 0600. The O10 filter selects a non-verified verdict, a failure code, a refusal, the turn limit, the turn deadline or a handoff |

- **Git gate** (S9.5 deferred, log D109: the `.jsonl` rule was not added). The `tracked-files` job also fails on any tracked `*.jsonl` outside `evals/recordings/` (S9.5). `.gitignore` gains `dale-export-*.jsonl`.

## 8. Page (`apps/web`)

- `client.ts` uses same-origin `fetch`, so the cookie goes with every request. On load the page reads `GET /v1/contract` and its `demo` field (DD42).
- Reducer additions: `demo: {notice, noticeAccepted}`, and a `blocked` state derived from the code: `demo_paused`, `demo_busy`, `rate_limited`, `demo_reset`, `notice_not_accepted` or `turn_deadline_exceeded`.
- On `demo_reset`, the reducer clears `pendingProposalId` and offers a new conversation (S19.2).
- New presentational components:
  - `NoticeBanner`: always visible in demo mode, links to `/privacidad`.
  - `AcceptNotice`: sends `{notice_version}` with the create request.
  - `DemoState`.
  - `ConversationReference`: shows `conversation_id`.
- The tool-trace panel stays (log D13). All copy is static Spanish in `i18n/es.ts`, and the owner approves it (hard gate 4).

## 9. Packaging, release, deploy

**Hosting since 2026-12-08 (log D194-D212).** This block is the current plan. The table after it is the VPS design: its `Dockerfile`, key-name scan, `PAGE`, `release.yml`, `check_release.py`, guarded paths, `scan_image.sh` and smoke rows still hold; the `deploy/compose.yml`, `deploy/Caddyfile`, root-only files and `deploy/server/dale-deploy.sh` rows are superseded, and the `deploy/deploy.sh` row is replaced as below.

| Piece | Plan |
|---|---|
| Web service | One Render free web service (512 MB, 0.1 CPU, sleeps after 15 idle minutes, wakes in about a minute) running `ghcr.io/leannunez/dale@sha256:…` from an image-backed service. Its environment sets `DALE_WEB_MODE=demo`, `DALE_WEB_BIND=0.0.0.0`, `DALE_WEB_PORT` (Render's port), the allowed host and origin (`<service>.onrender.com`), `DALE_DEMO_CLIENT_IP_HEADER=CF-Connecting-IP`, `DALE_DEMO_CONCURRENT_TURNS=2` (D206) and the other `DALE_DEMO_*` values of the runbook. URL: `https://<service>.onrender.com` (D197) |
| Secrets | In Render's environment only: the demo key, the session secret, and the app and verifier URLs. On the owner's machine only, outside the repository: the owner URL, the `postgres` password and the deploy hook URL (D200). No change to CI, the key-name scan or the image scan |
| Database | A Supabase free project in the region nearest the Render service. Every URL goes through the session pooler (IPv4, port 5432; direct connections are IPv6 only on free, and Render's egress is IPv4) with `sslmode=require`; the user is `<role>.<project ref>`, which Supavisor maps to the role, and no code reads it (`current_user` is the only identity check). The Data API is turned off, so PostgREST exposes no schema. The pause after 7 idle days is accepted (D195) and prevented by the keep-alive |
| Bootstrap (slice H2) | `db/roles.sql` without `NOSUPERUSER` in its `ALTER ROLE` and with an assertion that no Dale role is a superuser; a tracked psql script that includes it, runs `GRANT dale_owner TO CURRENT_USER WITH SET TRUE`, `CREATE DATABASE dale OWNER dale_owner` and sets the three passwords from `\getenv`. The owner runs it once, as `postgres`, from a pinned `postgres:17` container (17.6a). It also replaces `deploy/db/init.sh` for the local run |
| Session timeouts (slice H3, conditional) | Checked at 17.6a. If the pooler refuses the startup `options`, `app_engine` sets the three timeouts with `SET` in a `connect` event (D203) |
| Owner deploy (slices H4, H4b) | `deploy/deploy.sh [--first] <version>`: version and settings checked; one digest from `gh release view`; pull by digest and `:<version>` must resolve to it; `pause --reason deploy` (skipped with `--first`); `alembic upgrade head` as `dale_owner` in that image (failure: `resume --if-reason deploy`, exit 1); POST the deploy hook from `DALE_RENDER_DEPLOY_HOOK` with `imgURL` set to the digest (with `--first` and no hook set, it prints the image reference for the service's creation). `deploy/deploy.sh finish [--first] <version>` after the dashboard shows the deploy live: `deploy/smoke.sh`, then `resume --if-reason deploy` once on a pass (not with `--first`); a failing smoke resumes nothing and prints the rollback (D211). Every CLI and migration step is `docker run --rm` of the released image with an env file outside the repository |
| Operations (D210) | `pause`, `resume`, `status`, `reset` and `purge` run from the owner's machine in the released image against the pooler, as the app role; the state they touch is all in `demo.control` and the other demo tables. Rollback: the deploy hook with the previous release's digest, then smoke and resume (manual, D109). Spend-ledger backup: `pg_dump` of `demo.spend_day` and `demo.spend_request` from the owner's machine before each deploy (replaces D188's daily server dump). Logs: Render's log view, which is also the input of the latency reader (17.15a) |
| Keep-alive and dead-man alert (slice H5) | `.github/workflows/keepalive.yml`: every 6 hours and on `workflow_dispatch`; `permissions: {}`; no checkout, secret or third-party action; skipped while the repository variable `DALE_DEMO_URL` is unset; `curl` of `/health` with retries for up to 120 s, passing only on 200 with the JSON envelope (a sleeping service may answer a wake page first). A failed run emails the owner (D208) |
| Retired (slices H6-H8) | `deploy/Caddyfile`, `deploy/compose.yml`, `deploy/db/init.sh`, `deploy/server/dale-deploy.sh` and their tests; `scripts/local_demo_run.sh` runs the image with `docker run` and a throwaway Postgres instead. `deploy/smoke.sh` stays as is (D212) |

| Artifact | Content |
|---|---|
| `Dockerfile` | Three stages pinned by digest: the page build (`npm ci --ignore-scripts`), Python (`uv sync --locked --no-dev --no-editable`), and the runtime. The runtime copies the venv, `page/`, `migrations/`, `pyproject.toml` (alembic config) and `db/roles.sql`; runs as user 10001; sets `DALE_WEB_PAGE_DIR=/app/page`; runs `python -m dale.apps.web`. `.dockerignore` is an allow-list |
| `deploy/compose.yml` | *Superseded 2026-12-08 (log D212).* `db`: postgres:17@digest on a bridge, `127.0.0.1:5432:5432`, a volume, `deploy/db/init.sh` (runs `db/roles.sql`, creates the database owned by `dale_owner`, sets passwords from env). `app`: host network, `env_file: /etc/dale/app.env`, `read_only`, `cap_drop: [ALL]`, `no-new-privileges`, `stop_grace_period: 270s`, json-file logs at 10 MB × 5. `migrate`: profile `ops`, `env_file: /etc/dale/owner.env`, `alembic upgrade head`. No key name appears in any tracked file |
| `deploy/Caddyfile` | *Superseded 2026-12-08 (log D212).* `{$DALE_DOMAIN}` (log D14 pending); HSTS `max-age=31536000`; `request_body max_size 16KB`; `reverse_proxy 127.0.0.1:8000`. Caddy's default HTTP→HTTPS redirect stays; no response timeout |
| Root-only files | *Superseded 2026-12-08 (log D200): secrets live in Render's environment and on the owner's machine.* `/etc/dale/{app,owner,db}.env`, mode 0600, owned by root. The demo key and the session secret live only in `app.env` (log D3). The runbook names the variables; it is markdown, which the key-name scan does not read |
| Key-name scan | `scripts/check_no_api_key.sh` scans only `*.py *.sh *.toml *.yml *.yaml *.cfg *.ini *.json *.jsonl` outside `openspec`, with assignment-shaped patterns. It does not read `Dockerfile`, `deploy/Caddyfile`, `.env*`, `.dockerignore`, extensionless scripts or Markdown, so slice 14 extends it to `Dockerfile`, `deploy/Caddyfile`, `.env*`, `.dockerignore` and the extensionless scripts under `deploy/` |
| `PAGE` | `DALE_WEB_PAGE_DIR`, with the source-checkout default (`web.py:62` today). Demo mode exits 2 when the directory is missing |
| `release.yml` | Trigger: `push: tags: ['v*']` only. Jobs in order: `on-main` (`git merge-base --is-ancestor`), `ci` (`uses: ./.github/workflows/ci.yml`), `report` (`scripts/check_release.py`), `image` (`packages: write`: build, `scripts/scan_image.sh`, push `:<tag>`), `release` (`contents: write`; the digest goes in the body). Only `GITHUB_TOKEN` |
| `check_release.py` | Report `evals/reports/<tag>-<default model>.json`: `mode ∈ {live, record}` (both are live runs: `evals/harness/model.py:19-21, :75`; the v0.2 report says `record`); `commit` clean (no `-dirty`) and an ancestor of the tag; `model` equal to `MODEL_SETTINGS.model`; non-empty `snapshot_ids`; the four gates at 0, where unexpected writes means both `gates.disallowed_writes` and `metrics.unexpected_writes` (log D22, S3.7); `metrics.pass_3.cases == 40` and at least 35 cases passed. **Run selection** (log D21): the report is the newest by adding commit among `evals/reports/<tag>-<default model>*.json`, every run is committed (a failed one too), and when a measurement path (`evals/cases`, `evals/harness/grader.py` and what it imports, the claim list) differs between the ADR 0013 commit and the report commit, a file under `docs/decisions/` must have been added in that range (S3.5, S3.6). Also: 40 case files; `git diff --quiet <commit> <tag> -- <guarded paths>`; runtime prices equal to `pricing.toml`; the ADR 0013 commit precedes the first release report commit. As built (slice 15a, log D159-D161): it checks the checked-out commit, which the tag must name (`--before-tag` checks HEAD before tagging), reads the report from that commit's tree, picks the run with the highest suffix with runs 1 to n (D160) and exits 0, 1 or 2; slice 15b reads the guarded paths literally, ADR 0013 by its file name (D162), requires every commit adding ADR 0013 to precede every commit adding a report of the tag (D163), and counts 40 `*.yaml` entries and compares the default model's prices with the committed `pricing.toml` (D164). *Note 2026-11-30 (log D109, D185, D187): the run selection by adding commit and the S3.5-S3.6 measurement rule above are deferred (a process rule); the highest run suffix counts, and a modified, renamed or deleted run fails.* |
| Guarded paths | `src/dale`, `evals/cases`, `evals/harness`, `evals/conftest.py`, `evals/pricing.toml`, `migrations`, `db/roles.sql`, `uv.lock`, `pyproject.toml`, `docs/decisions/0013-*`, `scripts/check_release.py`. A constant in the script, which is itself guarded |
| `scan_image.sh` | Exports the image filesystem and fails on the key value pattern `sk-ant-[A-Za-z0-9_-]{20,}`, on any `.env*` file and on any `dale-export-*` file. It does not use key-name patterns, because the SDK's own source names `api_key` |
| `deploy/server/dale-deploy.sh` | *Superseded 2026-12-08 (log D211, D212).* Validates its arguments again. A **first deploy** (no `/opt/dale/state/current`) skips the pause: there is no app, and `demo.control` does not exist until the migration seeds it `paused, initial`. Otherwise: `pause --reason deploy`. Then: pull `@digest` and check that `:<v>` resolves to the same digest (S8.5); `migrate` (on failure: `resume --if-reason deploy` and exit 1, so the old image keeps serving, S8.3); `up -d app`; a local `/health` check with `Host` and `X-Forwarded-For`; record `current` and `previous`. `rollback` starts `previous` and checks its local `/health`, or stops the app when there is no previous version (S8.4). As built (slice 16a, log D174-D176): the image is pulled and checked before the pause, the pause and a resume use the running image and only a pause this run took is resumed, the records are written before the start, Docker before 28 is refused, and `rollback` is a runbook step (D109) |
| `deploy/deploy.sh` (owner) | *Replaced 2026-12-08 (log D211) by the Render form above.* Validates the version (`^v[0-9]+(\.[0-9]+){1,2}$`). Reads the digest with `gh release view`; exactly one `sha256:<64 hex>` is required. Runs `ssh "$DALE_DEPLOY_SSH" sudo /opt/dale/dale-deploy <v> <digest>`, then the public smoke check. **Smoke passes:** `resume --if-reason deploy`. A first deploy stays `paused, initial` until the owner resumes it by hand after a look. **Smoke fails:** `dale-deploy rollback`, the smoke check again against the previous version, and `resume --if-reason deploy` only if that smoke check passes; otherwise the demo stays paused. Exit 1 either way (S8.2). As built (slice 16b, log D178-D182): the rollback and the second smoke are the runbook's (D109), so a failing smoke resumes nothing, exits 1 and prints the rollback step; the resume is a second fixed remote command, `sudo /opt/dale/dale-deploy resume <v> <digest>`, which resumes only the `current` record; the domain and the destination come from `DALE_DOMAIN` and `DALE_DEPLOY_SSH`, checked before `gh` or `ssh`, the destination after `--` |
| Smoke (G9) | Over the public URL: `/health` returns 200 over HTTPS; HTTP answers 301 or 308 to HTTPS; HSTS is present; the CSP is on `/`; `POST /v1/conversations` with the allowed `Origin` and `{}` returns `notice_not_accepted`. From the owner's machine, ports 8000 and 5432 must not be connectable (refused or timed out). The smoke check never calls the model. *Note 2026-12-08 (log D212): unchanged on Render; HSTS now comes from the app (D199), the HTTP redirect from Render, and the port check only proves Render exposes no other port, since Postgres is Supabase's by design* |

## 10. Testing strategy

| Area | What | How |
|---|---|---|
| Deadline | S9.3-S9.8 and S9.11; `remaining < 1` sends nothing; `DeadlineExceededError` ordering; fingerprint pin; replay of every recording | A fake `anthropic` client whose `create` advances a fake monotonic clock and raises SDK errors built with `httpx.Response` (including the `retry-after` headers); an injected `sleep` |
| Statement timeout | S9.10; `connect_timeout` kept | Integration: `SELECT pg_sleep(6)` through a tool's data path gives `rules_unavailable` and no order |
| Visitors | S14.3-S14.6; concurrent presses both `verified` (S14.4) | Integration: real Postgres, replay model, real verifier subprocess |
| Registry | Caps; TTL at 29 and 30 min; in flight not expired; tombstones; drain atomicity; ownership; `InMemoryRegistry` with `visitor=None` | Unit, fake clock, `threading.Event` blocking fakes; v0.2 tests unchanged |
| Guard and session | S8.5-S8.10; cookie attributes; no cookie in local mode; no cookie on a page, static or other `GET`, and an existing session kept on a cross-site arrival (S2.3, S2.4); step order (§4); `{}` gives `notice_not_accepted`; no clear IP in logs (caplog); S11.5 body | `TestClient` with `client=("127.0.0.1", …)` and other peers |
| Limits | Create counters roll back together; the turn count rises only after step 8; the semaphore is released on a step 8 refusal | Integration |
| Ledger | Atomic reserve S4.4 (two threads, room for one); settle; unknown usage at worst case; restart S4.3; Buenos Aires day S4.7; fail closed S4.5 | Integration with real Postgres and a frozen clock |
| Reservation bound | `reserve ≥ actual cost` for every recorded call | Replay test over all recordings (usage in `message.usage`) |
| Prices | Runtime table equals `pricing.toml` | Unit |
| Control, CLI, scheduler, reset | S5.x, S6.x, S11.1-S11.7; a failed step-1 write; a dead scheduler gives `demo_paused`; the purge runs after a failed reset | Integration plus CLI `main(argv)` with captured output |
| Transcripts | S9.1-S9.4 and S9.6 (S9.5, S10.1 and S10.2 deferred, log D109); a write failure does not change the reply | Integration; a failing sink fake |
| Grants | `dale_app` per-table privileges; no `dale_verifier` `USAGE` on `demo`; revisions from 0006 on are additive | `has_table_privilege` and `has_schema_privilege`; DDL lint |
| Contract | v0.3 additive against the v0.2 goldens (S5.5); new codes mapped (S11.4); `notice.json` excluded from the size count | pytest goldens; `test_check_pr_size.py` |
| Page | Each state renders as text; reset clears the pending proposal; banner in every state; accept-to-start; reference shown | Vitest and Testing Library |
| Release | `check_release.py` table: `record` and `live` accepted, `replay` refused; S3.2-S3.7, S4.1-S4.6, S5.1-S5.4. Workflow: S1.3, S7.1, S7.2 (only `GITHUB_TOKEN`, no `ssh`) | pytest over temporary git repositories; `test_release_workflow.py` |
| Deploy | Argument validation; digest mismatch; migration failure; smoke failure; first deploy (no pause, stays `initial`); a failed smoke leaves the demo paused (the rollback is a manual runbook step, log D109) | pytest running the scripts with stub `docker`, `ssh`, `gh` and `curl` on `PATH` that log their argv |
| Packaging | No key names in tracked files (the script's real scope is in §9; slice 14 widens it); compose binds `127.0.0.1`; host network; `env_file` paths outside the repository | Unit over the YAML and Caddyfile |
| Hosting (2026-12-08, log D199-D211) | `DALE_WEB_BIND` only in demo mode and only `127.0.0.1` or `0.0.0.0`; HSTS in demo mode; the client IP header (one value, parsed whole, peer and `X-Forwarded-For` ignored, absent → `invalid_request`); `roles.sql` and the bootstrap run by a non-superuser `CREATEROLE CREATEDB` role on PostgreSQL 17, as on Supabase; the Render deploy script's order, refusals and the hook's `imgURL`; the keep-alive workflow (no secret, no permission, skipped with no URL) | Unit with `TestClient`; integration on CI's Postgres; stub `gh`, `docker` and `curl` on `PATH`; workflow YAML tests |

## 11. Threat matrix

| Boundary | Applicability | Design response | Planned RED tests |
|---|---|---|---|
| Documentation-like paths | N/A: nothing classifies or executes repository files by name. The `.dockerignore` allow-list is a packaging list, not execution | — | — |
| Git repository selection | Applicable: `check_release.py` runs `git` | Fixed argv with no shell; `cwd` is the repository root from `__file__`; revisions validated (40-hex commit, tag regex) before use; `--` before pathspecs | A commit holding `--upload-pack` text and a malformed tag are refused; pathspecs are literal |
| Commit state | N/A: nothing stages or commits | — | — |
| Push state | Applicable (image push): `docker push` of `ghcr.io/<repo>:<tag>` only after the earlier jobs | `needs:` chain; the tag comes from `github.ref_name` and is checked against the regex | A workflow test asserts `needs` and the regex step |
| PR commands | N/A: no PR automation | — | — |
| Shell and SSH (added row) | Applicable: `deploy.sh` and `dale-deploy.sh`. *Note 2026-12-08 (log D211, D212): the SSH path and `dale-deploy.sh` go; `deploy.sh` keeps the version and digest checks and adds `docker run` of the digest and a `curl` POST to the deploy hook, whose URL comes from the owner's environment and is never printed* | `set -euo pipefail`; version and digest checked by regex in both scripts; one fixed remote command; arguments quoted; no `eval`; the SSH destination comes from the owner's environment, never from the repository | `v0.3;rm -rf /`, a digest with a newline, two digests in the release body and an empty previous are refused before any `docker` or `ssh` call |
| Subprocess (added row) | Unchanged: the verifier spawn (fixed argv, stdin, 30 s). The CLI runs no subprocess | — | Existing tests |
| Exposure (added 2026-12-08, log D199) | Applicable: the demo binds `0.0.0.0` inside Render's container | Demo mode only, and only through `DALE_WEB_BIND`; local mode refuses the variable; `proxy_headers=False`; HSTS from the app; the guard's `Host` and `Origin` allow-list names only the `onrender.com` host | `DALE_WEB_BIND` in local mode exits 2; any other value exits 2; HSTS on every demo response, none in local mode |
| Client IP (added 2026-12-08, log D204) | Applicable: the per-IP limits key on a header Render's edge sets | Only `CF-Connecting-IP` or `True-Client-IP`, set by Cloudflare and overwriting a caller's value; exactly one field, parsed whole; `X-Forwarded-For` and the peer never read in that mode | Two fields, a port, a list, an empty value and a missing header give `invalid_request`; a forged `X-Forwarded-For` changes nothing; local mode reads no header |
| Credentials (added 2026-12-08, log D200, D201) | Applicable: database passwords travel to a public pooler; the deploy hook is a bearer URL | TLS (`sslmode=require`); three role passwords and no superuser in Dale's roles; the owner role and the hook only on the owner's machine; the Data API off; the hook never echoed by `deploy.sh` | `deploy.sh` output with the hook set holds no part of it; `roles.sql` raises on a superuser Dale role |

## 12. Observability

- One JSON log line per `/v1` request: route kind, status, code, conversation id, the first 8 hex digits of the session hash, latency in ms, model calls, tokens and cost in micros.
- One line per model attempt from the gate: outcome, tokens, cost, wait.
- No customer text, IP or user agent in either.
- `status` is the operator's view (§7), including the heartbeat age.
- An external free uptime check on `https://<domain>/health` (the owner chooses it), and the Console's spend alerts on the demo workspace (log D7). No browser SDK.
- *Note 2026-12-08 (log D208): the uptime check is the keep-alive workflow (§9): `/health` every 6 hours from GitHub Actions, a failed run being the alert. It does not see a paused demo (`/health` answers 200 while paused); the owner reads `status` after waking the host. The request log goes to Render's log view.*

## 13. Risks and rollback

| Risk | Mitigation |
|---|---|
| httpx timeouts bound phases, not total time | A non-streamed reply makes read ≈ total. The deadline check runs before every attempt. Measure p95 on the release live run (log D10) |
| The byte bound on input tokens is an assumption | The replay test over every recording; settlement uses the actual usage anyway |
| Worst-case charges during an API outage can exhaust the cap | Intended (fail closed). `status` shows open and unknown reservations. The cap resets on the Buenos Aires day |
| Conversation state is in memory only | A deploy or restart drops live conversations (accepted; restore is out of scope) |
| Session-cookie churn defeats per-session limits | Per-IP limits (60 turns and 4 conversations per day; 10 before log D111) are the real bound (log D17) |
| The contact email becomes public in settings and on the page | The owner provides a dedicated alias (hard gate 4) |
| 0.1 CPU on Render free (added 2026-12-08) | Measured: a confirm with its verifier takes 13 s against the 30 s verifier timeout; the concurrent-turn cap is 2 there (D206). A slower day shows as `turn_deadline_exceeded` or `rules_unavailable`, both fail-closed |
| Free-tier pauses and sleeps (added 2026-12-08) | Supabase pauses after 7 idle days and Render sleeps after 15 minutes: the keep-alive (D208) and the reset on wake (D207). Render may restart a free service at any time; the state is in Postgres, and live conversations are lost as on any restart |
| Provider limits change (added 2026-12-08) | The free tiers are the providers' to change; the image runs anywhere Docker does, and the bootstrap script needs only a `CREATEROLE CREATEDB` role, so a move is a new deploy, not a rebuild |

**Rollback.**
- The kill switch (`pause`) comes first.
- Rolling back is a manual runbook step (log D109): redeploy the previous digest, or after a release that added a migration start the old image by hand (log D176); the additive migrations keep it working (DD46).
- Every slice below is one revertible PR, and local mode keeps v0.2 behavior.
- *Note 2026-12-08 (log D210): on Render the rollback is the deploy hook with the previous release's digest (Render free also keeps the two latest deploys for its own rollback), then the smoke and the resume; the kill switch still comes first, run from the owner's machine. Suspending the service in the dashboard is the last step of the incident order.*

## 14. Decision records

| # | Title | Slice |
|---|---|---|
| 0009 | Public demo: demo mode, visitor customers (supersedes B65), caps and limits, spend cap and ledger, kill switch, in-process reset (DD26-DD27, DD31-DD33, DD37-DD40, DD43) | 1b |
| 0010 | Cookie session and CSRF; client IP from loopback (DD34-DD36). Amends 0005 | 1b |
| 0011 | Turn deadline and bounded retries (DD28-DD30). Amends 0004 D17 and B61 | 1a |
| 0012 | Hosting, packaging, release workflow, owner-run deploy, no key in CI (DD44-DD46; log D1-D3, D5). *Amended 2026-12-08 by a dated section (log D194-D212; slice H9b), with notes in 0005 (bind in demo mode) and 0010 (client IP header)* | 1b |
| 0013 | Release eval criterion, pre-registered: hard gates at 0 and pass^3 of at least 35 of 40, valid only for 40 cases (log D12). It must precede the first release live report | 1a |

## 15. Slice plan

Note (2026-11-28, log D106-D112): the remaining slices were replanned after the slice 10b audit; `tasks.md` holds the current order, the 600-line budget and the trims. The table below is the original plan.

Each figure is an upper bound of authored lines including tests; generated files, lockfiles and reports are excluded. Each target is at most 330.

| # | Slice | Depends on | ~Lines |
|---|---|---|---|
| 1a | ADR 0011 and ADR 0013 (criterion first) | — | 220 |
| 1b | ADRs 0009, 0010, 0012 | 1a | 330 |
| 2a | `Deadline`, the `ModelRequest` field, `TakeTurn` checks, tests | 1a | 300 |
| 2b | `TURN_DEADLINE_EXCEEDED` (catalog, 504, message), contract regeneration, `turn_deadline` startup validation (web and terminal) | 2a | 220 |

`tasks.md` refines 2a and 2b so each passes CI alone: the error code lands in 2a with the `Deadline` value (240), and the `TakeTurn` check moves to 2b with the startup setting (300).

| 2c | Adapter loop (DD29); fake-clock and SDK-error tests | 2b | 330 |
| 2d | `AttemptGate` port (unused yet), `app_engine` (DD30), S9.10, B61 comments and pins | 2c | 280 |
| 3 | `VisitorCustomers` port, application, SQL, integration tests | — | 300 |
| 4 | Create `dale.apps.demo` with `settings.py` (O1 parsing and validation); `DALE_WEB_MODE` and `DALE_WEB_PAGE_DIR` in `web.py` (no move); contracts 4, 13 and 14 | 2b | 320 |
| 5a | Migration 0006, `apps.demo.tables`, `env.py`, `roles.sql` header | 4 | 250 |
| 5b | Grant tests, additive-DDL lint | 5a | 180 |
| 6a | `prices.py`, sync test, reservation and cost functions, replay bound test | 5a | 300 |
| 6b | SQL ledger implementing `AttemptGate`, with integration tests (S4.x) | 6a, 2d | 330 |
| 7a | Control store; CLI `pause` and `resume`; `__main__` | 5a | 260 |
| 7b | CLI `status` (first fields) | 7a | 200 |
| 8a | New `WebErrorCode` values, `StartConversation`, `/v1/contract` `demo` field, `notice.json` and its size exclusion | 4 | 300 |
| 8b | Client IP (DD36) and guard step 2 | 8a | 220 |
| 8c | Session layer (DD34); local mode sets no cookie | 8b | 280 |
| 9a | Registry port change in `conversations.py`, `InMemoryRegistry`, `routes.py` callers (DD43) | 8a | 220 |
| 9b | `DemoRegistry`: caps, TTL, ownership, tombstones | 9a, 8c | 330 |
| 9c | `DemoRegistry`: in-flight counting and drain API | 9b | 240 |
| 9d | Demo route order (§4) and the policy port (fakes) | 9c | 300 |
| 9e | `apps.web_demo`: visitor backends, gate and control wiring | 9d, 3, 6b, 7a | 280 |
| 10 | SQL counters (one transaction per create) and the policy adapter (S3.x) | 9e | 320 |
| 11a | Transcript sink, SQL writer, usage and cost rows, write-failure counter | 10 | 330 |
| 11b | `purge` and `export`, the tracked-files `*.jsonl` rule, `.gitignore` | 11a | 300 |
| 12a | Scheduler tick: heartbeat, TTL sweep, nightly purge, liveness check at step 6 | 11a, 9c | 280 |
| 12b | Reset steps (§6), remaining `status` fields | 12a | 320 |
| 13a | Page: contract fetch, reducer states | 8a | 280 |
| 13b | Page: banner, accept step, reference, state components | 13a | 330 |
| 13c | Privacy page and `PageFiles` (DD41) | 13b | 240 |
| 14 | Dockerfile, `.dockerignore`, compose, Caddyfile, `db/init.sh`, file tests | 4 | 330 |
| 15a | `check_release.py`: report and criterion checks | 1a, 6a | 300 |
| 15b | `check_release.py`: guarded paths, prices, case count, history order | 15a | 240 |
| 15c | `ci.yml` `workflow_call`, `release.yml`, `scan_image.sh`, workflow test | 15b, 14 | 300 |
| 16a | `dale-deploy.sh` and stub-based tests | 15c | 320 |
| 16b | `deploy.sh`, smoke check, stub-based tests | 16a | 320 |
| 17 | README, runbook, `docs/releases/v0.3.md`, notice and privacy text approval. Then the user gates: live report, merge, tag, deploy | all | 250 |

*Note 2026-11-30 (log D106, D107): the table is the 400-line plan; the remaining slices run on a 600-line budget, in the order of the tasks file (the replan), with extra slices R1, R2, P, L, 12a2, 12b2, 15c2, 16a2, 17a.*

At most about 10,400 lines in 37 implementation slices (38 PRs with the planning slice 0). Since each figure is a ceiling, the expected total is about 8,500-10,000, inside the proposal's forecast. **400-line budget risk: High** per slice. Slices 3, 13a-13c, 14 and 15a-15b can run in parallel with the main chain.

*Note 2026-12-08 (log D213): phase H moves the demo to Render and Supabase, stacked on slice 18 after the planning slice HP. `tasks.md` holds the tasks; ceilings are counted lines under the 600 budget.*

| # | Slice | Depends on | ~Lines |
|---|---|---|---|
| H1 | `DALE_WEB_BIND` in demo mode, HSTS from the app, the client IP header; W1 and W8 amendments | 18 | 340 |
| H2 | `roles.sql` without `NOSUPERUSER`, the bootstrap script, a non-superuser integration test | H1 | 220 |
| H3 | Session timeouts with `SET` on connect (only if 17.6a shows the pooler refuses the options) | H2, 17.6a | 150 |
| H4 | `deploy.sh` for Render: digest, image check, pause, migrate, hook; G8 and G9 amendments | H2 | 360 |
| H4b | `deploy.sh finish`: smoke and resume | H4 | 250 |
| H5 | Keep-alive and dead-man workflow; O6 S6.4 amendment | H1 | 160 |
| H6 | Local run with `docker run` and the bootstrap script, no Caddy or Compose | H2 | 360 |
| H7 | Remove `dale-deploy.sh` and its test (deletion only) | H4b | 575 |
| H8 | Remove Caddy, Compose and `init.sh`; their file tests and scan cases | H6, H7 | 280 |
| H9 | Runbook for Render and Supabase | H8 | 360 |
| H9b | ADR 0012 section, notes in 0005 and 0010, READMEs, release notes, privacy page draft for 13c.3 | H9 | 220 |

## 16. Open questions

- [x] Log D14 (domain) blocks the Caddyfile value, the allow-list, the HSTS scope (`includeSubDomains` only on a dedicated domain) and the smoke check targets. Not blocking before slice 16. *Closed 2026-12-08 (log D197): `<service>.onrender.com`, HSTS without `includeSubDomains`.*
- [ ] The privacy contact and the notice wording come from the owner (hard gate 4); since 2026-12-08 also the hosting wording of log D205.

Unverified after the 2026-12-08 feasibility check (each is checked at the gate named, and a failure is a new decision row):

- [ ] The session pooler and the libpq startup `options` of `app_engine` (17.6a; decides slice H3).
- [ ] The pooler serves a database named `dale`, not only `postgres` (17.6a; fallback in log D201).
- [ ] The Supabase project's PostgreSQL major is 16 or later, which `WITH SET TRUE` needs (17.6a).
- [ ] The session pooler's pool size on the free tier against the host's one engine (SQLAlchemy's default 5 plus 10 overflow), the verifier's short connections and the CLI: in session mode each client holds a server connection (17.14, with 2 concurrent turns; fallback: a smaller pool, a new row).
- [ ] Render's real wake time, the reseed time at 0.1 CPU after a wake (what the waking visitor waits on `demo_paused`), and the shutdown grace a free instance gets before a stop: the drain bound and `stop_grace_period` assumed 270 s on Compose (17.14).
- [ ] Render's own health probe passes the guard (`Host`, client IP header); otherwise the service has no health check path (log D209; 17.14).
- [ ] Render redirects HTTP to HTTPS on `onrender.com` (the smoke checks it; 17.14).
- [ ] `CF-Connecting-IP` is overwritten for a caller who sets it: five creates from one machine with five forged values must meet the per-IP create limit at the same count as without them (17.15, the demo resumed).
- [ ] What a sleeping service answers a non-browser client before it wakes, which the keep-alive must retry past (H5 retries on anything but 200 with the envelope).
- [ ] Supabase counts the keep-alive's `SELECT 1` and the heartbeat writes as activity; GitHub disables a scheduled workflow after 60 days without repository activity, so a quiet repository stops both the alert and the keep-alive (the runbook says to re-enable it).
- [ ] Render's log retention on free, which bounds the latency reader's window (17.15a).
- Verified 2026-12-08 from Render's documentation: free web services have no shell (a paid feature) and no one-off jobs; cron jobs have a USD 1 monthly minimum, so none is free.
