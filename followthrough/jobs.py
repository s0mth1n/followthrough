"""Job types. Each is a pure pair: fold(events) -> state, decide(state, day) -> actions.
Nothing here touches the outside world, so a restart can always rebuild state from the log."""
import re

from .world import VENDORS

NUM = r"([\d,]+(?:\.\d+)?)"


def parse_quote(body):
    """Return (quote, partial). Never guesses a missing field."""
    rate = re.search(r"rate\D{0,12}" + NUM, body, re.I)
    freight = re.search(r"freight\D{0,12}" + NUM, body, re.I)
    lead = re.search(r"delivery in (\d+) days?", body, re.I)
    valid = re.search(r"valid (?:for )?(\d+) days?", body, re.I)
    found = [rate, freight, lead]
    if all(found):
        return {"rate": float(rate[1].replace(",", "")), "freight": float(freight[1].replace(",", "")),
                "lead_days": int(lead[1]), "valid_days": int(valid[1]) if valid else None}, False
    return None, any(found)


def missing_fields(body):
    """Names of the quote fields a reply left out, for a follow-up that asks for exactly those."""
    checks = {"rate": r"rate\D{0,12}[\d,]", "freight": r"freight\D{0,12}[\d,]", "delivery days": r"delivery in \d+ days?"}
    return [n for n, rx in checks.items() if not re.search(rx, body, re.I)]


def nm(v):
    return VENDORS.get(v, v)


def fold(events, job):
    done, inbound = {}, []
    for e in events:
        if e["kind"] == "action_done":
            a = e["data"]["action"]
            done[a["key"]] = {"day": e["day"], "event": e["id"], "action": a}
        elif e["kind"] == "inbound":
            inbound.append(e)
    return {"job": job, "done": done, "inbound": inbound}


def act(key, kind, to, purpose, body, sources=(), **extra):
    return {"key": key, "kind": kind, "sources": list(sources),
            "payload": {"to": to, "purpose": purpose, "body": body, **extra}}


def confidence(compliant, partial_vendors, margin_days, price_gap):
    """Documented in the README. Cap at 0.6 when only one quote backs the choice."""
    c = 0.4 + (0.2 if len(compliant) >= 2 else 0) + (0.15 if not partial_vendors else 0)
    c += (0.15 if margin_days >= 2 else 0) + (0.1 if price_gap >= 0.03 else 0)
    return round(min(c, 0.6 if len(compliant) < 2 else 0.95), 2)


class RfqFollowthrough:
    """Ask vendors for quotes, chase the quiet ones, compare, get approval, order once, close the loop."""

    @staticmethod
    def quotes(st):
        quotes, partial, missing = {}, {}, {}
        for e in st["inbound"]:
            q, part = e["data"].get("parsed") or (None, False)
            if not q and not part:
                q, part = parse_quote(e["data"]["body"])
            v = e["data"]["sender"]
            if v not in st["job"]["params"]["vendors"]:
                continue  # only the vendors this job asked can quote
            if q:
                quotes[v] = {**q, "event": e["id"], "day": e["day"]}
                partial.pop(v, None)
                missing.pop(v, None)
            elif part:
                partial[v] = e["id"]
                missing[v] = missing_fields(e["data"]["body"])
        st["missing"] = missing
        return quotes, partial

    @classmethod
    def decide(cls, st, day):
        j, done = st["job"], st["done"]
        p, jid = j["params"], j["id"]
        k = lambda *parts: ":".join((jid,) + parts)
        out = [act(k("rfq", v), "send_email", v, "rfq",
                   f"RFQ {p['material']}, {p['qty_tonnes']} t, needed within {p['needed_in_days']} days. "
                   "Please quote rate, freight and delivery days.")
               for v in p["vendors"] if k("rfq", v) not in done]
        if out:
            return out
        quotes, partial = cls.quotes(st)
        decided = any(x.startswith(k("po")) or x in (k("approval"), k("handoff")) for x in done)
        if not decided:
            for v in partial:
                if k("clarify", v) not in done:
                    out.append(act(k("clarify", v), "send_email", v, "clarify",
                                   f"Thanks for your reply. It is missing: {', '.join(st['missing'][v])}. Please send those."))
            for v in p["vendors"]:
                if v in quotes or v in partial:
                    continue
                n = sum(k("chase", v, str(i)) in done for i in (1, 2))
                last = done[k("chase", v, str(n))]["day"] if n else done[k("rfq", v)]["day"]
                last = max([last] + [e["day"] for e in st["inbound"] if e["data"]["sender"] == v])  # an ack counts as contact
                if n < 2 and day >= last + 2:
                    out.append(act(k("chase", v, str(n + 1)), "send_email", v, f"chase{n + 1}",
                                   f"Following up on our RFQ for {p['material']}. Please send your quote."))
            if len(quotes) == len(p["vendors"]) or day >= j["created_day"] + p["quote_deadline_days"]:
                out += cls.evaluate(st, quotes, partial, k)
            return out
        if k("approval") in done and k("handoff") not in done and not any(x.startswith(k("po")) for x in done):
            return cls.await_approval(st, quotes, k, day)
        po = [x for x in done if x.startswith(k("po"))]
        if po:
            winner = po[0].split(":")[-1]
            for v in p["vendors"]:
                if v == winner and k("award", v) not in done:
                    out.append(act(k("award", v), "send_email", v, "award", "We are awarding the order to you. PO follows."))
                elif v != winner and k("regret", v) not in done:
                    out.append(act(k("regret", v), "send_email", v, "regret", "Thanks for quoting. We went with another vendor."))
        return out

    @staticmethod
    def await_approval(st, quotes, k, day):
        ask = st["done"][k("approval")]
        rec = ask["action"]["payload"]
        reply = [e for e in st["inbound"] if e["data"]["sender"] in APPROVERS and e["id"] > ask["event"]]
        if not reply:
            age = day - ask["day"]
            if age >= 4 and k("approval", "escalate") not in st["done"]:
                return [act(k("approval", "escalate"), "request_approval", "backup_approver", "approval",
                            f"Approver has not answered in {age} days. " + ask["action"]["payload"]["body"],
                            ask["action"]["sources"], recommend=rec["recommend"], amount=rec["amount"],
                            confidence=rec["confidence"], why=rec["why"], snap=rec["snap"])]
            if age >= 2 and k("approval", "remind") not in st["done"]:
                return [act(k("approval", "remind"), "notify_human", "human", "reminder",
                            "Reminder, order approval is waiting: " + ask["action"]["payload"]["body"],
                            ask["action"]["sources"], reason="approval pending")]
            return []
        last = reply[-1]
        if last["data"]["body"].strip().upper() != "APPROVED":  # exact word from the approver channel, nothing else counts
            return [act(k("handoff"), "notify_human", "human", "handoff", "Approval was declined or not understood, nothing ordered.",
                        [last["id"]], reason="approval declined")]
        now = quotes.get(rec["recommend"])
        if not now or (now["rate"], now["freight"], now["lead_days"]) != tuple(rec["snap"]):
            return [act(k("handoff"), "notify_human", "human", "handoff",
                        "The vendor changed its price or lead time after approval was requested. Nothing ordered, re-check needed.",
                        [last["id"], now["event"]] if now else [last["id"]], reason="price or lead time changed after approval request")]
        if now.get("valid_days") is not None and day > now["day"] + now["valid_days"]:
            return [act(k("handoff"), "notify_human", "human", "handoff",
                        f"The approved quote expired on day {now['day'] + now['valid_days']}. Nothing ordered, ask the vendor to confirm.",
                        [last["id"], now["event"]], reason="quote expired before approval")]
        return [act(k("po", rec["recommend"]), "place_po", rec["recommend"], "po", "",
                    [last["id"], *ask["action"]["sources"]], amount=rec["amount"], confidence=rec["confidence"], why=rec["why"])]

    @staticmethod
    def evaluate(st, quotes, partial, k):
        p = st["job"]["params"]
        ok = {v: q for v, q in quotes.items() if q["lead_days"] <= p["needed_in_days"]}
        src = [q["event"] for q in quotes.values()] + list(partial.values())
        if not ok:
            reason = "no quote meets the lead-time need" if quotes else "no vendor sent a usable quote"
            return [act(k("handoff"), "notify_human", "human", "handoff", f"Needs a person: {reason}.", src, reason=reason)]
        landed = {v: q["rate"] * p["qty_tonnes"] + q["freight"] for v, q in ok.items()}
        ranked = sorted(landed, key=landed.get)
        best = ranked[0]
        gap = (landed[ranked[1]] - landed[best]) / landed[ranked[1]] if len(ranked) > 1 else 0
        conf = confidence(list(ok), list(partial), p["needed_in_days"] - ok[best]["lead_days"], gap)
        why = f"{nm(best)} lowest landed cost Rs {landed[best]:,.0f} among {len(ok)} compliant of {len(quotes)} quotes"
        if conf < 0.5:
            return [act(k("handoff"), "notify_human", "human", "handoff", f"Low confidence ({conf}): {why}.", src,
                        reason="low confidence", confidence=conf)]
        # a PO cannot be undone, so a person always signs off first
        return [act(k("approval"), "request_approval", "human", "approval", f"Approve order to {nm(best)}? {why}.",
                    src, recommend=best, amount=landed[best], confidence=conf, why=why,
                    snap=[ok[best]["rate"], ok[best]["freight"], ok[best]["lead_days"]])]

    @classmethod
    def plan(cls, st):
        done, jid, p = st["done"], st["job"]["id"], st["job"]["params"]
        quotes, partial = cls.quotes(st)
        has = lambda pre: any(x.startswith(jid + ":" + pre) for x in done)
        closed = has("handoff")
        steps = [("Send RFQs to vendors", "done" if all(f"{jid}:rfq:{v}" in done for v in p["vendors"]) else "pending"),
                 ("Collect quotes, chase quiet vendors", "done" if has("approval") or closed or has("po") else
                  f"waiting ({len(quotes)}/{len(p['vendors'])} in)"),
                 ("Compare and recommend", "done" if has("approval") or has("po") else "blocked" if closed else "pending"),
                 ("Human approval", "done" if has("po") else "blocked" if closed else
                  "waiting" if has("approval") else "pending"),
                 ("Place order", "done" if has("po") else "blocked" if closed else "pending"),
                 ("Tell vendors", "done" if has("award") and has("regret") else "pending")]
        return [dict(step=s, status=t) for s, t in steps]

    @classmethod
    def summary(cls, st, day):
        done, jid = st["done"], st["job"]["id"]
        keyed = lambda pre: [d for x, d in done.items() if x.startswith(jid + ":" + pre)]
        po, appr, hand = keyed("po"), keyed("approval"), keyed("handoff")
        if hand:
            pl = hand[0]["action"]["payload"]
            return dict(state="handed_off", answer=pl["body"], confidence=pl.get("confidence"),
                        handoff=dict(needed=True, reason=pl.get("reason")), sources=hand[0]["action"]["sources"])
        if po:
            pl = po[0]["action"]["payload"]
            rec = appr[0]["action"]["payload"] if appr else pl
            return dict(state="ordered", answer=f"PO placed with {nm(pl['to'])} for Rs {pl['amount']:,.0f}. {rec.get('why', '')}",
                        confidence=rec.get("confidence"), handoff=dict(needed=False), sources=po[0]["action"]["sources"])
        if appr:
            pl = appr[0]["action"]["payload"]
            return dict(state="awaiting_approval", answer=pl["body"], confidence=pl["confidence"],
                        handoff=dict(needed=True, reason="order needs human approval"), sources=appr[0]["action"]["sources"])
        quotes, partial = cls.quotes(st)
        return dict(state="awaiting_quotes", answer=f"{len(quotes)} of {len(st['job']['params']['vendors'])} quotes in.",
                    confidence=None, handoff=dict(needed=False), sources=[q["event"] for q in quotes.values()])


class DeliveryFollowthrough:
    """Get a dispatch date from a vendor after a PO; escalate if it lands after the date the site needs it."""

    @staticmethod
    def eta(st):
        for e in reversed(st["inbound"]):
            if e["data"]["sender"] != st["job"]["params"]["vendor"]:
                continue
            m = re.search(r"dispatch\D{0,40}day (\d+)", e["data"]["body"], re.I)
            if m:
                return int(m[1]), e["id"]

    @classmethod
    def decide(cls, st, day):
        j, done = st["job"], st["done"]
        p, jid = j["params"], j["id"]
        k = lambda *parts: ":".join((jid,) + parts)
        if k("confirm") not in done:
            return [act(k("confirm"), "send_email", p["vendor"], "confirm_request",
                        f"Please confirm the dispatch date for {p['po_ref']}.")]
        if k("handoff") in done:
            return []
        got = cls.eta(st)
        if got:
            eta, ev = got
            if eta > p["needed_by_day"]:
                reason = f"vendor dispatch day {eta} is after the day {p['needed_by_day']} the site needs it"
                return [act(k("handoff"), "notify_human", "human", "handoff", f"Schedule risk: {reason}.", [ev],
                            reason=reason, confidence=0.9)]
            return []
        n = sum(k("chase", str(i)) in done for i in (1, 2))
        last = done[k("chase", str(n))]["day"] if n else done[k("confirm")]["day"]
        if n < 2 and day >= last + 2:
            return [act(k("chase", str(n + 1)), "send_email", p["vendor"], f"chase{n + 1}", "Still need the dispatch date.")]
        if n == 2 and day >= last + 2:
            return [act(k("handoff"), "notify_human", "human", "handoff", "Vendor silent after two chases.",
                        reason="vendor silent after two chases", confidence=0.9)]
        return []

    @classmethod
    def plan(cls, st):
        done, jid = st["done"], st["job"]["id"]
        got, closed = cls.eta(st), (jid + ":handoff") in done
        return [dict(step="Ask vendor for dispatch date", status="done" if jid + ":confirm" in done else "pending"),
                dict(step="Get a dispatch date (chase if quiet)", status="done" if got else "blocked" if closed else "waiting"),
                dict(step="Check date against site need", status="done" if got else "pending")]

    @classmethod
    def summary(cls, st, day):
        done, jid = st["done"], st["job"]["id"]
        hand = done.get(jid + ":handoff")
        if hand:
            pl = hand["action"]["payload"]
            return dict(state="handed_off", answer=pl["body"], confidence=pl["confidence"],
                        handoff=dict(needed=True, reason=pl["reason"]), sources=hand["action"]["sources"])
        got = cls.eta(st)
        if got:
            return dict(state="confirmed", answer=f"Vendor dispatches on day {got[0]}, in time.", confidence=0.9,
                        handoff=dict(needed=False), sources=[got[1]])
        return dict(state="awaiting_vendor", answer="Waiting for a dispatch date.", confidence=None,
                    handoff=dict(needed=False), sources=[])


APPROVERS = ("human", "backup_approver")
REGISTRY = {"rfq_followthrough": RfqFollowthrough, "delivery_followthrough": DeliveryFollowthrough}
