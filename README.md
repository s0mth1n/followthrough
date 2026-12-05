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
naive           3      24          14    2        1
checkpoint      3      14           3    2        1
full            4      11           0    1        0
```

- `naive`: state in memory. Every kill restarts the jobs and re-sends.
- `checkpoint`: durable log, no outbox. A kill between send and save duplicates it, including a PO.
- `full`: the outbox. Four kills, two gateway faults, zero duplicates, one PO.

The scenario: three vendors quote steel. One answers late and only after a chase, one is too slow on delivery (lead 16 days against a need of 12) and is excluded, one wins on landed cost. The order is above the approval limit, so a person approves, then the PO goes out. A second job, a delivery confirmation, ends with a schedule-risk handoff because the vendor dispatch day is after the site date.

## Run it

Python 3.10+, standard library only.

```
python -m followthrough.demo          # the comparison above
python -m unittest discover -s tests -t .
python -m followthrough.mcp_server    # MCP over stdio, state in $FT_STATE (default ./state)
```

MCP tools: `submit_job`, `get_status`, `list_jobs`, `advance_days`, `record_human_decision`, `get_event_log`. `get_status` returns text and `structuredContent`:

```
{"state": "awaiting_approval", "answer": "Approve order to B? B lowest landed cost Rs 1,158,000 among 2 compliant of 3 quotes.",
 "confidence": 0.9, "handoff": {"needed": true, "reason": "order needs human approval"},
 "sources": [{"event_id": 18, "day": 5, "kind": "inbound", "excerpt": "Rate Rs 57,200 per tonne, ..."}], ...}
```

## Confidence

Starts at 0.4. Adds 0.2 for two or more compliant quotes, 0.15 if no reply was partial, 0.15 if the winner beats the lead-time need by 2 days or more, 0.1 if it beats the runner-up by 3% or more. Capped at 0.6 with a single compliant quote. Below 0.5 the job hands off to a person instead of asking for approval.

## Limits

- All vendors, replies and the human approver are a synthetic simulator (`followthrough/world.py`). Vendor names are marked synthetic. No real data is used.
- Reconcile needs a lookup by key on the real gateway. For email that is the Message-ID in the sent folder; for a PO, an external reference field. Adapters for a real mail and ERP system are not built.
- The reply parser handles the quote format in the simulator. Free-form quotes would need a model in front of it, with the same partial-field rule.
- A quote that arrives after the decision is logged but does not change the order.
- Time is simulated in whole days.
