# Spec: demo-operations (v0.3 "Probalo vos")

New capability. Behavior only; structure and storage are decided in design. Keywords follow RFC 2119. All data is fictitious ("Distribuidora El Hornero"); IP addresses come from documentation ranges. Requirement prefix `O` (operations); `D` is taken by the decision log.

## Purpose

The controls a public demo needs so anyone can try Dale from a link with no risk to the owner's account: visitor sessions and limits, a spend cap, a kill switch, a notice, saved transcripts and a nightly reset. Web behavior is in `web-channel`; turn deadline in `verified-order` R9; release and deploy in `release-gate`.

Terms: **demo mode** and **local mode** as in `web-channel`. **Day** = a calendar day in America/Argentina/Buenos_Aires. **Control state** = the persistent running/paused flag with its reason. **Spend ledger** = the persistent record of model cost. **Model request** = one request attempt to the model API, retries included.

## Settings and defaults

All values are settings (decisions D6, D8, D9, D10, D11); defaults:

| Setting | Default |
|---|---|
| Concurrent turns (global) | 4 |
| Live conversations (global, `web-channel` W17) | 10 |
| Conversations per session per day | 3 |
| Customer turns per conversation | 20 |
| Presses per conversation | 20 (added 2026-11-28, log D111) |
| Turns per IP per day | 60 |
| Conversations per IP per day | 4 (amended 2026-11-28, log D111: was 10, the live cap, so one address could hold every live slot) |
| Idle TTL (`web-channel` W17) | 30 min |
| Conversation lifetime (`web-channel` W17) | 120 min (added 2026-11-28, log D123) |
| Turn deadline (`verified-order` R9) | 90 s |
| Daily spend cap | USD 0.50 |
| Transcript retention | 30 days |
| Transcript events per conversation | 500 (added 2026-11-28, log D111) |
| Nightly reset | 04:00 America/Argentina/Buenos_Aires |
| Reset drain bound | 240 s |

## O1. Demo mode

Demo controls MUST be active only in demo mode. In demo mode the host MUST refuse to start when any required demo setting is missing or invalid: the limits above, the spend cap, a price entry for the configured model, the session secret, the template customer and the privacy contact. In local mode none of O2-O11 applies.

- **S1.1 Incomplete settings (negative)** Given demo mode and no privacy contact configured, then the host refuses to start.
- **S1.2 Local mode** Given no demo settings, then the host starts with v0.2 behavior and reads no control state, ledger or session.

## O2. Visitor session

The host MUST identify each visitor by a random, unguessable session ID carried in the session cookie (`web-channel` W8) and MUST store only a keyed hash of it. A conversation MUST be bound to the session that created it. A request for a conversation with no session cookie, or with another session's, MUST be rejected with `conversation_not_found`. A conversation-creation request (`POST /v1/conversations` (read-only)) with no valid session MUST receive a new session. No other route sets the cookie: a page, static or other `GET` MUST NOT set it, and any other request with no valid session gets `conversation_not_found`. A cross-site top-level arrival (such as the CV link, where `SameSite=Strict` sends no cookie) therefore cannot overwrite an existing session (D24).

- **S2.1 Issued** Given a visitor with no cookie, when a conversation is requested, then a session cookie is set and only its keyed hash is stored.
- **S2.3 No cookie on a page (negative)** Given a visitor with no cookie, when the page, `/privacidad` or a static file is requested with `GET`, then the response sets no cookie.
- **S2.4 Cross-site arrival keeps the session** Given a visitor with a live session who arrives from another site by a top-level link, so that the browser sends no cookie, when the page loads, then no cookie is set and the next conversation request from the same browser still carries the original session cookie, unchanged.
- **S2.2 Foreign session (negative)** Given a conversation created by session A, when session B sends a message or presses Dale for it, then the request gets `conversation_not_found` and nothing executes.

## O3. Visitor and global limits

In demo mode the host MUST enforce, before any turn or model call:

| Limit | Exceeded code |
|---|---|
| Conversations per session per day | `rate_limited` |
| Customer turns per conversation | `rate_limited` |
| Presses per conversation (added 2026-11-28, log D111) | `rate_limited` |
| Turns per IP per day | `rate_limited` |
| Conversations per IP per day | `rate_limited` |
| Concurrent turns | `demo_busy` |

A rejected request MUST execute nothing, MUST NOT call the model and MUST NOT consume a turn. Per-IP counters MUST be keyed by a keyed hash whose key changes at least daily; the IP in clear MUST NOT be written to the database, logs or transcripts. Counters MAY reset on a host restart. When a limit cannot be evaluated, the request MUST be rejected.

- **S3.1 Session conversations** Given a session that created 3 conversations today, when it requests a 4th, then it gets `rate_limited` and no visitor customer is created.
- **S3.2 Conversation turns** Given a conversation with 20 customer turns, when a 21st message arrives, then it gets `rate_limited` and the model is not called.
- **S3.3 IP turns** Given 60 turns today from `203.0.113.7` across several sessions, when a 61st arrives from that IP, then it gets `rate_limited`.
- **S3.4 Concurrent turns** Given 4 turns in flight, when a 5th turn is requested in another conversation, then it gets `demo_busy`.
- **S3.5 Limit store fails (negative)** Given the counter store raises an error, when a turn is requested, then it is rejected and the model is not called.
- **S3.7 IP conversations (negative)** Given 4 conversations created today from `203.0.113.7` across sessions that cleared their cookie, when a 5th is requested from that IP, then it gets `rate_limited` and no visitor customer is created (amended 2026-11-28, log D111: was 10 and an 11th).
- **S3.8 Conversation presses (negative)** (added 2026-11-28, log D111) Given a conversation with 20 presses, a replayed press included, when a 21st press arrives, then it gets `rate_limited`, no verifier is spawned, nothing is confirmed and no transcript row is written.
- **S3.9 Press of an id that is not pending (negative)** (added 2026-11-28, log D111) Given demo mode, when a press names an id that is not the pending proposal, then it gets `proposal_not_found` or `proposal_not_pending` with its notice and no verifier is spawned (`web-channel` W13).
- **S3.6 No clear IP (negative)** Given any number of requests, then no database row, log line or transcript contains a client IP in clear.

## O4. Spend cap and ledger

In demo mode, before each model request the host MUST check that today's recorded spend plus the reservations of requests in flight plus the worst-case cost of this request does not exceed the daily cap; otherwise the request MUST NOT be sent. The worst-case cost MUST use the request's maximum output tokens and an upper bound of its input tokens, at the model's prices in a dated runtime price table inside the `dale` package. The check and the reservation MUST be atomic with respect to other model requests. After each request the host MUST record its cost from the reported usage in the spend ledger, which MUST survive restarts and the nightly reset; a request whose usage is unknown MUST be recorded at its worst-case cost. A refused request MUST end the turn as a failed turn with `model_unavailable` (`verified-order` R9) and no order. A turn or conversation request MUST get `demo_paused` while today's spend plus the worst-case cost of one request exceeds the cap. The cap MUST fail closed: when the ledger cannot be read or written, no model request MUST be sent.

- **S4.1 Under the cap** Given today's spend well under USD 0.50, when a turn runs, then each request is sent and its cost is recorded.
- **S4.2 Cap reached (negative)** Given today's spend plus the worst-case cost exceeds USD 0.50, then the request is not sent, no order is created, and the next turn gets `demo_paused`.
- **S4.3 Restart (negative)** Given the ledger at the cap and a host restart, when a turn is requested, then it gets `demo_paused` and no request reaches the API.
- **S4.4 Concurrent reservations (negative)** Given room for only one worst-case request, when two turns request a model call at once, then exactly one request is sent.
- **S4.5 Ledger unreadable (negative)** Given the ledger cannot be read, then no request is sent and the turn gets `demo_paused`.
- **S4.6 Usage unknown** Given a request that times out with no usage reported, then the ledger records its worst-case cost.
- **S4.7 New day** Given yesterday ended at the cap, when a turn arrives after midnight in Buenos Aires, then requests are sent again.
- **S4.8 No price entry (negative)** Given demo mode and a configured model missing from the price table, then the host refuses to start.

## O5. Kill switch

In demo mode the host MUST read the control state before each turn, each conversation creation, each press and each model request. When it is paused, or cannot be read, the host MUST treat the demo as paused: new conversations, turns and presses get `demo_paused`, and an in-flight turn's next model request is not sent (the turn ends as in O4). A pause MUST take effect without a restart. The control and spend answer read before a request is admitted MAY be up to 1 s old, so a turn or press admitted within 1 s of a pause, of a resume or of the control row becoming unreadable is judged on the old answer; a turn's model requests never use it (amended 2026-11-28, log D98). `GET /health`, the contract and the page MUST stay served while paused. No HTTP route MAY change the control state.

- **S5.1 Pause** Given a running demo, when the operator pauses it, then the next turn or press admitted more than 1 s after the pause gets `demo_paused` and the model is not called; within that second a turn still sends no model request, because each attempt reads the switch uncached, and a press may still run (amended 2026-11-28, log D98).
- **S5.2 Unreadable is paused (negative)** Given the control state cannot be read, when a turn or press is requested, then a turn or press admitted more than 1 s later gets `demo_paused` and nothing executes; within that second a turn sends no model request and a press may still run (amended 2026-11-28, log D98).
- **S5.3 Mid-turn pause (negative)** Given a turn in flight, when the demo is paused before its next model request, then that request is not sent and no order is created.
- **S5.4 No admin route (negative)** Given the route table, then no route reads or changes the control state.
- **S5.5 Resume** Given a paused demo, when the operator resumes it, then the next turn is handled.

## O6. Operator CLI

An operator CLI run on the server MUST provide `pause`, `resume` and `status`, plus `export` (O10, deferred 2026-11-28, log D109) and `purge` (O9). `pause` and `resume` MUST be idempotent and MUST exit non-zero when the control state cannot be written. `status` MUST report the control state and reason, today's and this month's spend against the cap, live conversations, turns today, failures in the last 24 hours and the last reset result, and MUST NOT print customer text, IPs, session IDs or keys. `status` MUST exit 4 when the demo is paused or the host is not reporting, so an alert can watch the exit code alone (added 2026-11-28, log D111).

- **S6.1 Status** Given a running host, when `status` runs, then it prints the listed fields and no customer text.
- **S6.2 Write fails (negative)** Given the control state cannot be written, when `pause` runs, then it exits non-zero and reports the failure.
- **S6.3 Idempotent** Given a paused demo, when `pause` runs again, then the state stays paused and the command succeeds.
- **S6.4 Alerting exit** (added 2026-11-28, log D111) Given a control state that reads paused, with any reason, or a heartbeat that is missing, older than 2 minutes or more than 5 s in the future, when `status` runs, then it prints the same lines and exits 4; a field it cannot read still exits 1, which takes precedence, and a running demo with a fresh heartbeat exits 0.
- **S6.5 Sleeping host (added 2026-12-10, log D207, D208, D225)** On Render free the host sleeps after 15 idle minutes and a sleeping host writes no heartbeat, so its heartbeat ages past 2 minutes and `status` exits 4 until it wakes: S6.4 holds unchanged and a sleep is not by itself an alert. The dead-man is therefore not `status` but the keep-alive workflow's GET `/health` every 6 hours (a 200 with the JSON envelope within 120 s; a failed run is the alert). A paused demo still answers `/health` 200, so the keep-alive does not alert on it; a paused demo is read by `status` after a wake (the runbook wakes the host with `/health` first).

## O7. Notice and accept-to-start

In demo mode the page MUST always show a Spanish banner stating that this is an automated test assistant, that the data is fictitious, that visitors must not type real personal data, and that conversations are kept for the retention period, with a link to the privacy page. The host MUST NOT create a conversation unless the request carries acceptance of the current notice version; otherwise it MUST reply `notice_not_accepted`. The accepted version MUST be recorded with the conversation's transcript. A new notice version MUST require a new acceptance. The wording MUST be approved by the owner before release.

- **S7.1 Banner** Given the demo page, then the banner is visible in every page state and links to the privacy page.
- **S7.2 Not accepted (negative)** Given a request to create a conversation without acceptance, then it gets `notice_not_accepted`, no visitor customer is created and the model is not called.
- **S7.3 Stale version (negative)** Given an acceptance of an older notice version, then the request gets `notice_not_accepted`.

## O8. Privacy page

In demo mode the host MUST serve a static `/privacidad` page from the same origin with the page's CSP (`web-channel` W10). It MUST state, in Spanish, the purpose of storage, what is stored, that IP and user agent are not stored, the retention period, and the deletion contact from settings.

- **S8.1 Content** Given a request for `/privacidad`, then it returns the page with the CSP, the retention period and the configured contact.

## O9. Transcripts and retention

In demo mode the host MUST save, per conversation: customer text, shown events, tool traces, verdicts, failure codes, per-request usage and cost, the accepted notice version, the session's keyed hash and times. Transcripts MUST NOT contain an IP, user agent, raw session ID, cookie, request headers or key. Transcripts MUST survive the nightly reseed and MUST be purged once older than the retention period, at least nightly. The page MUST show the current conversation's reference, and the privacy page MUST ask a visitor to include it in a deletion request. The operator MUST be able to delete one conversation's transcripts by that reference with `purge`. A transcript write failure MUST be logged and counted in `status` and MUST NOT change the turn's outcome. A conversation's transcript MUST NOT grow past the event cap (setting): a write past it MUST be refused and counted apart from failed writes (amended 2026-11-28, log D123: was counted as a failed write), and a request the limits refuse MUST write no row (added 2026-11-28, log D111). Log lines MUST NOT contain customer text, IPs, user agents or raw session IDs. Raw transcripts and exports MUST NOT be committed; the tracked-files CI gate MUST fail when an export file is tracked (deferred 2026-11-28, log D109): no export file is written while O10 is deferred.

- **S9.1 Saved** Given a conversation with a turn and a press, then its transcript holds the customer text, shown events, trace, verdict, usage and notice version.
- **S9.2 No identifiers (negative)** Given any transcript row, then it contains no IP, user agent, raw session ID or header.
- **S9.3 Retention** Given transcripts aged 31 and 29 days, when the nightly purge runs, then only the 31-day transcript is deleted.
- **S9.4 Deletion request** Given a conversation ID, when `purge` runs for it, then none of its transcript rows remain.
- **S9.6 Reference shown** Given a live conversation, then the page shows its reference, and `purge` with that reference deletes that conversation's transcript rows only.
- **S9.7 Event cap (negative)** (added 2026-11-28, log D111) Given a conversation whose transcript holds 500 events, when a later reply would write more, then no row is written for that conversation from then on, each refused write increments the full counter, not the failure counter, and logs a warning (amended 2026-11-28, log D123), the reply is unchanged, and other conversations still write.
- **S9.8 Paused turn (negative)** (added 2026-11-28, log D111) Given a turn the turn checks refuse with `demo_paused`, then no transcript row is written for it.
- **S9.5 Export not committable (negative)** (deferred 2026-11-28, log D109) Given an export file added to the index, then the tracked-files gate fails.

## O10. Failure export

Note (deferred 2026-11-28, log D109): the whole requirement and its scenarios S10.1 and S10.2 are deferred past v0.3; cases are written by hand from `status` and the transcripts meanwhile.

`export --since <date> --only-failures` MUST write JSONL with one line per conversation within retention that had a non-verified verdict, a catalog or transport failure code, a refusal, the turn limit, the turn deadline or a handoff. It MUST include no data O9 forbids. Cases are written from it by hand; no automatic conversion exists.

- **S10.1 Only failures** Given one verified conversation and one with a `mismatch` verdict, when the export runs, then only the second appears.
- **S10.2 Beyond retention (negative)** Given `--since` earlier than the retention period, then purged conversations do not appear.

## O11. Nightly reset

At the reset time the host MUST, in order: pause with reason `reset`; drain, waiting until no turn or press is in flight, up to the drain bound (setting, default 240 s); end every live conversation; reseed the `erp` data, removing visitor customers and their orders, and delete brain rows of ended conversations; purge expired transcripts (O9); resume. The reseed MUST NOT touch the control state, spend ledger, sessions or transcripts. Until the host restarts, an ID ended by the reset MUST get `demo_reset`. The reseed MUST NOT run while any conversation is live or any request is in flight. If the drain exceeds its bound or the reseed fails, the demo MUST stay paused and `status` MUST report the failure. The reset MUST NOT resume a demo the operator paused. The host MUST refuse to start unless the drain bound is above max(turn deadline + 5 s statement round + 30 s verifier timeout, 60 s press wait + 30 s verifier timeout) + 30 s margin (D23). A reply that trickles in has no hard upper bound, because the HTTP read timeout applies to each chunk: this is a residual risk, and a drain that times out keeps the demo paused.

- **S11.1 Reset** Given live conversations and none in flight, when the reset runs, then they end, their IDs get `demo_reset`, visitor customers are gone, the template remains, and the demo resumes.
- **S11.2 In flight waits** Given a turn in flight at 04:00, then the reseed starts only after it ends, and a request arriving meanwhile gets `demo_paused`.
- **S11.3 Drain timeout (negative)** Given a request still in flight when the drain bound elapses, then no reseed runs and the demo stays paused.
- **S11.7 Drain bound too small (negative)** Given a turn deadline of 90 s and a drain bound of 155 s or less, or a drain bound of 240 s with a turn deadline of 180 s, then the host refuses to start.
- **S11.4 Reseed fails (negative)** Given the reseed raises an error, then the demo stays paused and `status` reports it.
- **S11.5 Operator pause kept** Given the operator paused the demo before the reset, then after the reset it is still paused.
- **S11.6 Demo data kept** Given ledger entries and transcripts within retention, then the reset leaves them unchanged.
- **S11.8 Deploy pause defers (negative)** (added 2026-11-28, log D109) Given the demo is `paused(deploy)` when a reset is due, then the reset runs no step, logs it and counts a reset failure, and it runs at the first tick after that pause ends. A deploy pause taken while the demo is `paused(reset)` takes that pause over and asks for the reset again, so a reset never lifts the pause during a deploy (added 2026-11-30, log D158). A `resume --if-reason deploy` that finds a reset pending hands the pause back to `reset` instead of lifting it, so the requested reset lifts it only on `ok` (added 2026-11-30, log D172).
- **S11.9 Crash-left reset pause** (added 2026-11-28, log D109) Given a host that starts with the control state `paused(reset)` left by a crash or a failed reset, then its first tick finishes the reseed (the registry is empty at startup, so the drain and the ending are immediate) and resumes, since the reset owns that pause; if that reseed fails, the demo stays paused and `status` reports it.
- **S11.10 Sleeping host (added 2026-12-10, log D207, D225)** Given a host that sleeps through the reset time, then the reset runs at the first tick at or after that time, and a sleeping host's first tick is the one right after its wake, which runs before any conversation exists; the existing rule stays (one reset per reset-time slot, no reseed under a live conversation) and a rule of "reset when over 24 h passed" is not adopted. A visitor who wakes the demo after the reset time may see `demo_paused` while the reseed runs.
