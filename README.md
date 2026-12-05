# followthrough

Kaya AI Grand Challenge, Track 01, challenge 1.3: work that takes days, not minutes.

**Team:** [TEAM MEMBER NAMES AND COLLEGES, fill in before submitting]

followthrough is an agent Amber can call over MCP to run procurement jobs that take days: request quotes, chase vendors who go quiet, compare what comes back, ask a person to approve, place the order, and tell the losing vendors. It can be killed at any moment and restarted without sending a second email or placing a second order.

## The problem

A long job outlives its process. The process gets killed, the vendor answers three days late, the email API times out after the email was delivered. A loop that keeps its state in memory starts over and re-sends. A loop that checkpoints state still fails in one spot: it sends, dies before it saves, and sends again on resume. For a purchase order that is a double order.

## How it works

- **Event log.** Everything that happens (vendor replies, our actions) is appended to a SQLite log. Job state is rebuilt from the log. There is no other state.
- **Pure decisions.** Each job type is two pure functions: `fold(events)` and `decide(state, day)`. They never touch the outside world, so a restart rebuilds the same state and reaches the same decisions.
- **Outbox with reconcile.** Before an email or PO goes out, the intent is written to the outbox under a deterministic key (`rfq-steel:po:B`). On any retry or restart the engine first asks the gateway whether that key already landed. If it did, the action is marked done, not repeated. This covers a kill between send and save and a timeout after delivery.
- **No invented data.** Quotes are parsed with a strict parser. A reply missing a field is flagged as partial and never filled in. Vendor text is only data: reading it can't trigger an action.
- **Sources, confidence, handoff.** Every status names the event rows behind the answer, a confidence score, and whether a person is needed.

Two job types share the engine: `rfq_followthrough` and `delivery_followthrough` (confirm dispatch after a PO, escalate if it lands after the date the site needs it). Adding a third means writing a `fold` and a `decide`.

## Proof: three modes, same decision logic, real SIGKILLs

`python -m followthrough.demo` runs the same 14-day scenario three ways and kills the process with SIGKILL at chosen points. The vendor world also injects two gateway faults: one timeout after delivery, one failure before delivery. The only difference between modes is durability.

```
mode        kills  emails  dup emails  POs  dup POs
naive           3      23          14    1        0
checkpoint      3      15           3    2        1
full            4      12           0    1        0
```

- `naive`: state in memory. Every kill restarts the jobs and re-sends.
- `checkpoint`: durable log, no outbox. A kill between send and save duplicates it, including a PO.
- `full`: the outbox. Four kills, two gateway faults, zero duplicates, one PO.

The scenario: three vendors quote steel. One answers late and only after a chase, one is too slow on delivery (lead 16 days against a need of 12) and is excluded, one wins on landed cost. A PO always needs a human yes. The approver is on leave: a reminder goes out at day 7, the request escalates to a backup approver at day 9, the backup approves on day 10, then the PO goes out. If the winning vendor's price or lead time changes after the request, or its quote has expired ("valid 7 days" from the reply day), the job hands off to a person instead of ordering. A second job, a delivery confirmation, ends with a schedule-risk handoff because the vendor dispatch day is after the site date.

### Chaos test

`python -m followthrough.chaos` kills the process once at every action boundary (13 actions in a clean run) and compares each run with a clean run.

```
mode        no-kill dups  kill points  more dups than no-kill  end state differs  audit unclean
full                   0           26                       0                  0              0
checkpoint             1           13                      13                  0             13
naive                  1           13                      13                  0            n/a
```

`audit` is the check that does not trust the engine. It lists every action the engine says it did, then compares that with what the target system (here the simulated mail and ERP gateway) actually holds. The event log is also hash-chained: each row's hash covers the one before, so an edited or deleted row is reported as `log_broken_at`. This detects tampering after the fact; it does not prevent someone with write access from rebuilding the whole chain. It reports orphaned effects (the target has it, the ledger does not), unconfirmed actions (the ledger says done, the target has nothing), duplicates and anything still in flight. After every kill in `full` mode the audit is clean. After a kill in `checkpoint` mode it is not: 13 of 13. A ledger that says "done" is not proof; the target is the oracle. (The naive mode keeps no ledger across restarts, so there is nothing to audit.) The idea of checking against a target-side record follows the fault-injection study at https://arxiv.org/abs/2611.23353v2, which separates duplicate suppression from recovery.

### Digest and board for a project manager

`get_digest(since_day)` lists every reply and action after that day in order, with event ids, and names the jobs that need a person now.

`get_board` sorts every job into needs action, at risk, unconfirmed or confirmed, with the number that matters: days late for a delivery whose dispatch date is after the site need, days left for one that has no date yet, and the event ids it rests on. Example from the demo: "PO-2041 dispatches day 13, 3 days after the site needs it (day 10)".


## Run it

Python 3.10+, standard library only.

```
python -m followthrough.demo          # the comparison above
python -m followthrough.chaos         # one kill at every action boundary (about 10 s)
python -m unittest discover -s tests -t .
python -m followthrough.mcp_server    # MCP over stdio, state in $FT_STATE (default ./state)
```

MCP tools: `submit_job`, `get_status`, `list_jobs`, `advance_days`, `record_human_decision`, `get_report`, `get_event_log`, `get_board`, `audit`, `get_digest` (10 tools). `get_status` also carries the job `plan`. It returns text and `structuredContent`:

```
{"state": "awaiting_approval", "answer": "Approve order to B? B lowest landed cost Rs 1,158,000 among 2 compliant of 3 quotes.",
 "confidence": 0.9, "handoff": {"needed": true, "reason": "order needs human approval"},
 "sources": [{"event_id": 18, "day": 5, "kind": "inbound", "excerpt": "Rate Rs 57,200 per tonne, ..."}], ...}
```

Only the approver channel can approve, and only the exact word APPROVED counts. Replies from anyone who is not a vendor on the job are logged and ignored. A vendor that acknowledges ("will revert shortly") is not chased again until two days after that message, and a job waits for a vendor that sent a partial reply until the quote deadline.

A partial reply (a rate but no freight, say) gets one follow-up that names exactly the missing fields, instead of a generic chase. Nothing missing is filled in.

## Confidence

Starts at 0.4. Adds 0.2 for two or more compliant quotes, 0.15 if no reply was partial, 0.15 if the winner beats the lead-time need by 2 days or more, 0.1 if it beats the runner-up by 3% or more. Capped at 0.6 with a single compliant quote. Below 0.5 the job hands off to a person instead of asking for approval.

## Models, cost, response time

The demo run uses no model: 0 tokens, 0 cost. 15 simulated days across 2 jobs take about 10 ms (0.7 ms per tick). `followthrough/extract.py` is an optional model extractor for free-form quotes. It accepts a value only if it appears verbatim in the vendor's text, runs once at ingest, and logs the result, so replays never call the model. It is unit-tested with stubs and has not been run against a live model; with one, expect a few hundred tokens per vendor reply.

## Limits

- All vendors, replies and the human approver are a synthetic simulator (`followthrough/world.py`). Vendor names are marked synthetic. No real data is used.
- Reconcile needs a lookup by key on the real gateway. For email that is the Message-ID in the sent folder; for a PO, an external reference field. Adapters for a real mail and ERP system are not built.
- The built-in reply parser handles the quote format in the simulator. Free-form quotes go through the optional extractor, which is not tested against a live model.
- A quote that arrives after the decision is logged but does not change the order.
- Time is simulated in whole days.
