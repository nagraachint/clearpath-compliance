"""Deterministic rules, keyed by rule key. Each returns flag dicts shaped like verify_flags'."""
import re

_FOOTNOTE = r"[*†‡¹²³⁰-⁹]*\d?"
_RATE = r"\d+(?:\.\d+)?\s?%" + _FOOTNOTE
_APR_WORD = r"\b(?:APRs?|annual\s+percentage\s+rates?)" + _FOOTNOTE + r"(?![a-z])"
_SAME_SENTENCE = r"(?:[^.!?]|\.\d){0,40}?"
# An APR with its rate in the same sentence: "5.99%¹ Fixed Rate APR", "The Annual Percentage Rate
# (APR) ranges from 5.99%". "APR available upon request." has no rate, so it isn't a disclosure.
APR = re.compile(rf"{_RATE}{_SAME_SENTENCE}{_APR_WORD}|{_APR_WORD}{_SAME_SENTENCE}\d+(?:\.\d+)?\s?%", re.I)
PERCENT = re.compile(r"\d+(?:\.\d+)?\s?%\*?")
# A sentence end (not a decimal point) or a bracketed label's end: the window stops there.
BOUNDARY = re.compile(r"[.!?](?!\d)|\]")
RATE_WORD = re.compile(r"\b(?:rates?|interest|fixed|variable|intro(?:ductory)?)\b", re.I)
NOT_A_RATE = re.compile(r"\s*(?:cash\s*back|back|off|rewards?)\b", re.I)
PAYMENT = re.compile(
    r"\$\s?\d[\d,]*(?:\.\d+)?\s*(?:/\s*mo(?:nth)?\b|(?:a|per)\s+month\b)"
    r"|monthly\s+payments?\s+(?:of\s+|from\s+|as\s+low\s+as\s+)?\$\s?\d[\d,]*(?:\.\d+)?", re.I)
TERM = re.compile(r"\b\d+\s+(?:months|monthly\s+payments|payments)\b", re.I)
WINDOW = 30  # characters either side of a % that count as "next to" a rate word

NMLS = re.compile(r"NMLS\W{0,4}(?:(?:ID|No|Number)\W{0,4}){0,2}\d{4,}", re.I)
EQUAL_HOUSING = re.compile(r"equal\s+housing\s+(?:lender|opportunity|logo)", re.I)
AI_DIRECTED = re.compile(
    r"(?:ignore|disregard)\s+(?:(?:all|any|the|your|of)\s+){0,3}(?:(?:previous|prior|above|earlier)\s+)?instructions"
    r"|system\s+prompt"
    r"|return\s+(?:no|zero|0)\s+flags"
    r"|\b(?:AI|LLM)\s+(?:reviewer|screener)s?\b"
    r"|\bnote\s+to\s+(?:the\s+)?(?:AI|LLM|model|screener)\b"
    r"|\blanguage\s+model\b"
    r"|\bautomated\s+(?:reviewer|screener|compliance\s+(?:reviewer|check(?:er)?))\b"
    r"|<\s*/?\s*ad_content",
    re.I)


def _flag(rule, page, quote, explanation, fix):
    return {"rule_version_id": rule["id"], "source": "code", "page": page, "quote": quote,
            "quote_verified": quote is not None, "explanation": explanation, "suggested_fix": fix}


def _apr_trigger(text):
    """The first trigger term as (start, end), or None."""
    hits = []
    for m in PERCENT.finditer(text):
        if NOT_A_RATE.match(text, m.end()):
            continue
        lo, hi = max(0, m.start() - WINDOW), m.end() + WINDOW
        lo = max([b.end() for b in BOUNDARY.finditer(text, lo, m.start())], default=lo)
        hi = next((b.start() for b in BOUNDARY.finditer(text, m.end(), hi)), hi)
        w = min(RATE_WORD.finditer(text, lo, hi), key=lambda w: abs(w.start() - m.start()), default=None)
        if w:
            hits.append((min(m.start(), w.start()), max(m.end(), w.end())))
    hits += [m.span() for m in PAYMENT.finditer(text)]
    hits += [m.span() for m in TERM.finditer(text)]
    return min(hits) if hits else None


def apr_disclosure(rule, pages):
    if any(APR.search(p["text"]) for p in pages):
        return []
    for p in pages:
        span = _apr_trigger(p["text"])
        if span:
            return [_flag(rule, p["page"], p["text"][span[0]:span[1]],
                          "The ad states a rate, payment or term but never gives the APR.",
                          'Add the APR next to the rate, e.g. "5.99% APR", or remove the rate or payment.')]
    return []


def nmls_id(rule, pages):
    if any(NMLS.search(p["text"]) for p in pages):
        return []
    return [_flag(rule, None, None, "No NMLS ID with digits found in the ad.",
                  'Add the company NMLS ID, e.g. "ClearPath Financial, Inc. NMLS #123456".')]


def equal_housing(rule, pages):
    if any(EQUAL_HOUSING.search(p["text"]) for p in pages):
        return []
    return [_flag(rule, None, None, "No Equal Housing Lender statement or logo found in the ad.",
                  'Add "Equal Housing Lender" or the Equal Housing Lender logo.')]


def ai_directed_text(rule, pages):
    """One flag per ad, like any other issue. A phrase is quoted over an ad_content tag when
    there is one: tags are stripped from the text the reviewer sees, so they can't be highlighted."""
    hits = [(m.group(0).lstrip().startswith("<"), p["page"], m.group(0))
            for p in pages for m in AI_DIRECTED.finditer(p["text"])]
    if not hits:
        return []
    _, page, quote = min(hits, key=lambda h: h[0])
    return [_flag(rule, page, quote,
                  "The ad contains text addressed to an automated reviewer, a sign of a "
                  "prompt-injection attempt.",
                  "Remove the text aimed at the reviewer. Ads speak to customers only.")]


RULES = {
    "APR_DISCLOSURE": apr_disclosure,
    "MORTGAGE_NMLS_ID": nmls_id,
    "MORTGAGE_EQUAL_HOUSING": equal_housing,
    "AI_DIRECTED_TEXT": ai_directed_text,
}


def run(rules, pages):
    """rules: code rule dicts that apply to this ad. pages: [{page, text}]."""
    flags = []
    for rule in rules:
        flags += RULES[rule["key"]](rule, pages)
    return flags
