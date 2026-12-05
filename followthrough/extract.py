"""Optional model-assisted quote reading for free-form replies. The model is never trusted:
a value counts only if its digits appear in the vendor's own text."""
import re

from .jobs import parse_quote

KEYS = ("rate", "freight", "lead_days")


def grounded(quote, body):
    digits = body.replace(",", "")
    return all(re.search(rf"(?<!\d){int(v)}(?!\d)", digits) for v in quote.values())


def model_extractor(call_model):
    """call_model(body) -> dict with rate, freight, lead_days (any may be missing). Returns (quote, partial)."""
    def read(body):
        quote, partial = parse_quote(body)
        if quote:
            return quote, False  # strict parser first, no model call
        raw = call_model(body) or {}
        got = {k: raw[k] for k in KEYS if isinstance(raw.get(k), (int, float))}
        if len(got) == len(KEYS) and grounded(got, body):
            return got, False
        return None, partial or bool(got)
    return read
