# Quote Agent — design (draft, 2026-12-08)

Status: **P0 + Demo B (Phase 2 Shadow, supplier quotes) built 2026-12-08**: `/quote/agent/`,
`services/agent.py`, task `run_quote_agent`, migrations 0018–0019. How it works: `CONTEXT_quote.md` §6
"Quote Agent". Rules: `AGENTS_quote.md` "Quote Agent". Demo A (Phase 1 RFQs + the hand-entered team
baseline) built the same day: `/quote/agent/rfqs/`, `services/agent_rfq.py`, migration 0020. It's
deterministic (no AI) and sends nothing. Still to build: packhouse replies, Live mode.

Differences from the plan below, as built: Demo B needs **no extra Claude call**. The existing email scan
reads the email; the agent matches and checks in code, so its only AI cost is the scan. There's no
`QuoteAgentToolCall` table yet (no tool calls). The on/off switch is a single `agent_enabled` setting on
the Agent page, and spend is capped by `scan_daily_spend_usd` (default $2/day) on automatic scans.

## 1. The idea in one paragraph

The Quote Agent is an extra employee that works the Quotes app all day. It does the legwork:
researching solicitations, picking suppliers, reading supplier replies, building cost and bid drafts,
and noticing what's overdue. **It never talks to a supplier and never submits anything.** Every
outbound email, every quote that goes on the books, and every bid is a human click. The agent's
output is a queue of *proposals* that reps accept, edit, or reject.

## 2. Ground rules (non-negotiable)

1. **Reads anything, writes only its own tables.** The agent writes `QuoteAgent*` rows and nothing
   else. A business write (RFQ queued, quote saved, bid staged) only happens when a human accepts a
   proposal. Accept calls the existing service function with *the human* as `user`, so the person is
   the actor of record and every existing rule and audit trail still applies.
2. **No supplier contact, ever.** The agent's tool list does not include `rfq.send_supplier_rfqs`,
   `packhouse.send_requests`, `outbound.send_supplier_mail`, `bids.export_bids`, or `save_bids(mark_ready=True)`.
   Tools it doesn't have can't be misused, even by a prompt injection buried in a supplier email.
3. **Numbers come from code.** Landed cost, unit/total math, and markups go through `services/cost.build`.
   The model chooses inputs and explains them. It never does the arithmetic itself.
4. **Every step is logged.** Each run, model call, tool call, and proposal is stored, along with the
   agent's reasoning and the data it looked at.
5. **One switch turns it off.** See §4.

## 3. The agent is a user

Create a Django user named **Quote Agent**, with `AppPermission` for `quote` only and no login.
Because it's a real user:
- the queue's "who is reviewing" badge, the 20-minute SOL claims (`QuoteSolicitation.try_claim`), and
  `walk.claim_next` keep the agent and reps from working the same SOL at the same time;
- activity shows up as "Quote Agent" everywhere, which is what management will understand.

## 4. On / off

Three layers, all read from the database on every step (the `app_settings` pattern, so every worker
sees a change right away):

| Control | Where | Effect |
|---|---|---|
| `agent_mode` = **Off / Shadow / Live** | Quotes → Settings (new "Agent" section), audited via `QuoteSettingChange` | Off: nothing runs. Shadow: proposals are made but hidden from reps. Live: proposals show up in the app. |
| Per-job toggles (`agent_job_triage`, `agent_job_inbox`, …) | Same section | Run only the jobs you want. |
| `agent_live_users` | Same section | In Live mode, only these reps see suggestions. Use it for a pilot. |
| `agent_daily_budget_usd` | Same section | The agent stops for the day when it hits the cap (`APIUsageLog`, `APIBudget`). |
| `ScheduledTask.is_enabled` on `run_quote_agent` | Admin | Hard stop at the scheduler. |

The agent re-checks `agent_mode` **between every tool call**, so flipping it to Off stops a run
partway through, not at the end of the batch.

## 5. Jobs (the legwork)

Each job works one item at a time (one SOL or one email per conversation, with a turn limit). There
is never one giant conversation.

| # | Job | Trigger | What it does | Proposal it makes | Accept calls |
|---|---|---|---|---|---|
| J1 | **Queue triage** | After each DIBBS import, plus a morning pass | For each new Matched SOL: lines, approved sources, recent DLA buys, matched suppliers, supplier research, NSN sources. Recommends which suppliers to RFQ, or No bid with a reason. | `rfq` (suppliers + why) or `no_bid` | `rfq.queue_rfqs` / existing No bid action |
| J2 | **Unmatched rescue** | Morning pass | For Unmatched SOLs: `nsn_sources.build_sources`, approved-source CAGEs, FLIS. Finds directory suppliers that should be linked and CAGEs worth a lead. | `manual_match` / `lead` | `matching.add_manual_match` / `leads.get_or_draft` |
| J3 | **Inbox to quote** | After the email pipeline marks an email **Quote ready** | Takes the existing scan result, matches it to SOL lines and the supplier, and fills in the entire quote drawer (cost, ARO, MOQ, packaging, freight). | `supplier_quote` (pre-filled drawer) | `quotes.save_supplier_quote` |
| J4 | **Follow-ups** | Daily | RFQs `SENT` with no reply as the return-by date gets close; packhouse requests with no answer. | `follow_up` (drafted email text) | Opens the existing send flow. The human presses Send. |
| J5 | **Bid prep** | When a SOL has its quotes in | Picks the best quote per line and suggests a markup using `outcomes` history (similar NSNs, past win/loss margins). Runs preflight. | `bid` (staged, not ready) | `bids.save_bids(mark_ready=False)` |
| J6 | **Daily digest** | 7 am | Due today/tomorrow, waiting on suppliers, quotes ready to bid, yesterday's wins and losses. | `digest` (shown on the Agent page) | — |

**Never in its tool list:** sending anything, exporting the BQ, marking bids ready, blocking senders,
committing capability imports, deleting anything, or changing settings.

Recommended first build: **J1 + J3**. They're the biggest time sinks, and J3 builds on the email
scan you already have.

## 6. Data model (new, all in `quote`)

- `QuoteAgentRun`: job, mode, started/finished, items processed, tokens, cost, error.
- `QuoteAgentToolCall`: run FK, tool name, arguments (JSON), result size, ms, error.
- `QuoteAgentProposal`:
  - kind, target (SOL / email / RFQ), payload (JSON in the same shape the accept function takes),
    reasoning text, sources looked at, and mode (shadow/live)
  - status: `proposed / accepted / edited / rejected / superseded / expired`, with `decided_by` and
    `decided_at`
  - **`review_rating`** (Correct / Partly / Wrong + note), set when a rep spot-checks a Shadow
    proposal. Reps work in the third-party quoting tool today, so this is the only accuracy measure
    available during Shadow.
- No changes to existing quote tables. In Live, accepting an `edited` proposal records the
  difference between the agent's version and what the human saved. That's the agent's report card.

## 7. Tools (thin wrappers over `quote/services/`)

Read tools return compact JSON. Each wraps an existing function and follows its rules (MSSQL chunking
and the rest).

- Queue/SOL: `queue.build_queue_rows` (filtered), SOL detail, `drawer.solicitation_group`,
  `quote_review.solicitation_suppliers`, `quote_review.waiting_groups`
- Suppliers: `supplier_research.get_award_summary / get_approved_sources / get_open_solicitations /
  get_sam_entity`, `capabilities.capability_counts`, `rfq.resolve_recipients` (to check a supplier
  can be reached)
- Parts: `nsn_sources.build_summary`, `queue.latest_unit_costs`, `packhouse.packaging_requirements`,
  `packhouse.history`
- Mail: the email row, the `QuoteEmailScan` result, `mailbox.find_sol_numbers / find_nsns`
- Money: `cost.build`, `bids.preflight`, `outcomes.rows / trends`
- Write (its own tables only): `propose(kind, target, payload, reasoning)`

## 8. Where reps see it (Live mode)

- Queue: an "Agent: RFQ 3 suppliers" or "Agent: No bid" chip on the row.
- SOL workspace: an agent card at the top with its suggestion, its reasoning, and Accept / Edit / Reject.
- Mailbox: on a Quote-ready email, **Log supplier quote** opens with the agent's values filled in,
  each field marked as agent-filled.
- New **Agent** page (`/quote/agent/`): the on/off status, today's runs, open proposals, the digest,
  the scorecard, and spend.

## 9. Demo with real data: "what it would have done"

**Constraint:** the reps quote in a third-party tool, not in this app. Shadow mode **can't see what
reps actually did**, so it can't score itself against them. Shadow therefore shows *what the agent
would have done*, on real data, for the stages it can see:

- **Quote app Phase 1** (solicitations, matching, RFQs): DIBBS imports already put every real SOL in
  the app.
- **Quote app Phase 2** (supplier replies, quotes): the reps' third-party RFQs get their replies at
  the `quotes@` inbox, and the email pipeline already reads that inbox (read-only Graph, and it never
  marks anything read).

Phases 3 and 4 (bid staging / BQ, and post-award "Our Bids") wait until reps actually work Phases 1–2
in the app. Bids need in-app quotes, and outcomes need in-app bids.

### 9a. Phase 1 Shadow: "RFQs we could send per day" (J1 + J2)
- Every day the agent works the real queue and drafts the RFQs it would send. **Nothing is sent and
  no `QuoteRFQ` row is created.** The drafts live in `QuoteAgentProposal`.
- Draft emails use the real template (`rfq.compose_message` with unsaved RFQ objects) and the real
  recipients (`rfq.resolve_recipients`), so the demo shows the exact email a supplier would have received.
- **Daily report:** new SOLs in · SOLs it would RFQ · suppliers per SOL · **RFQ emails it would send**
  (one consolidated email per supplier, same as the RFQ Queue) · no-bids with reasons · Unmatched SOLs
  it rescued (new supplier or lead) · SOLs it skipped because no supplier could be reached · cost.
- **Baseline is entered by hand.** The third-party tool only shows its numbers on screen, with no export.
  The Agent page gets a small daily entry box ("RFQs the team sent today", plus an optional SOL count) so
  the report can put the team's number next to the agent's. That comparison is the headline for management.

### 9b. Phase 2 Shadow: "quotes it would have logged" (J3)
- Requires the existing **Email scanning** switch to be on. Sync, triage and the Claude scan already run
  every 5 minutes, and that pipeline never saves a quote.
- For each reply it identifies as a quote, the agent links it to the SOL/lines and the supplier and
  builds the full quote it would have logged (unit cost, ARO, MOQ, terms, packaging, freight, landed
  cost via `cost.build`). The result is stored as a proposal only.
- **Gotcha:** these replies answer RFQs sent outside the app, so there are no `QuoteRFQ` rows. Most
  replies keep the SOL number, and `mailbox.auto_link` handles those. A small minority don't (their own
  quote form, a new thread, an NSN or part number only). For those the agent proposes a match from the
  NSN / part number / sender against open SOLs and never writes the link. The report shows the two
  groups separately, "SOL in email" and "matched without SOL", because the second group is exactly the
  work reps do by hand today.
- **Daily report:** quote replies received · fully extracted · matched to a SOL and supplier · needs a
  human (missing price, unknown sender, etc.) · median time from the email landing to the draft being ready.
- **Spot-check:** a few reps rate about 10 of these a day against the real email (Correct / Partly /
  Wrong). That gives management a real accuracy number without anyone changing how they work.

### 9c. The demos: two separate ones
- **Demo A, Phase 1 (RFQs).** It's simulated: the third-party tool sends the real RFQs, so this shows
  what the agent *would* send. The agent's RFQs per day next to the hand-entered team number, then 2–3
  real SOLs: the SOL came in → these suppliers, and why → here's the exact draft email.
- **Demo B, Phase 2 (`quotes@` inbox).** **All real data:** real supplier replies to the team's real
  RFQs. Quote replies received per day, how many it turned into a complete quote, how many it matched
  with no SOL number in the email, accuracy from spot-checks, time from the email landing to the draft
  being ready, and cost per day. Then 2–3 real replies: the email → the quote it built.
- Each demo has a management version (the numbers) and a user version (the walk-through, plus the
  Accept / Edit / Reject buttons they'll get in Live mode).
- **Rehearsal:** dry-run in dev with `seed_quote_demo` before anyone sees it.

## 10. Build phases (tied to the Quote app's phases)

- **P0, foundation:** agent user, Agent settings section (Off / Shadow / Live + job toggles + budget),
  `QuoteAgentRun` / `ToolCall` / `Proposal`, run loop + read-only tools, `run_quote_agent` task,
  Agent page with status, kill switch, and daily reports. Tests: the tool list has no send / export /
  `QuoteRFQ`-creating function, and Off stops a run partway through.
- **P1, Phase 2 Shadow (J3):** quote drafts from `quotes@` replies, the no-SOL matching, spot-check ratings.
  **Demo B.** This one goes first because it's all real data and it builds on the email pipeline that already exists.
- **P2, Phase 1 Shadow (J1 + J2):** draft RFQs, the hand-entered baseline, the "RFQs per day" report. **Demo A.**
- **P3, Live for Phases 1–2:** once reps move their RFQs into the app, pilot reps get Accept / Edit /
  Reject in their normal screens. Accepted RFQs still go through the RFQ Queue, where a human presses Send.
- **P4, Phases 3–4 (J5 bid prep, J4 follow-ups, J6 digest):** only after Phases 1–2 have real in-app
  history to test against. Optional auto-apply for proven low-risk kinds, and an optional MCP server.

## 11. Open questions for Dion

1. Who are the spot-checkers / pilot reps?
2. Daily spend cap to start with?
3. Should J3 also handle packhouse replies (`packhouse.record_reply`), or just supplier quotes for now?

Answered 2026-12-08: the third-party tool's RFQ counts are view-only, so the baseline is entered by hand.
Most replies come back to `quotes@` with the SOL number, but a minority don't. Two separate demos.
