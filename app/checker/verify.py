"""Find a quote in the ad's text. The same span drives verification and <mark> highlighting."""
import unicodedata

REPLACE = {
    "‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'",
    "“": '"', "”": '"', "„": '"', "″": '"',
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "―": "-",
    "−": "-", "…": "...",
}
DROP = {"​", "‌", "‍", "⁠", "﻿", "­"}
HYPHENS = {"-", "‐", "‑"}


def _normalize(text):
    """Normalized text plus, for each of its characters, the (start, end) it came from in text."""
    chars, starts, ends = [], [], []
    space = True  # drops leading whitespace
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in HYPHENS and i > 0 and (text[i - 1].isalnum() or unicodedata.combining(text[i - 1])):
            j = i + 1
            while j < n and text[j] in " \t":
                j += 1
            if j < n and text[j] in "\r\n":
                while j < n and text[j].isspace():
                    j += 1
                i = j
                continue
        # A base character and its combining marks go through NFKC together, so "e" + U+0301
        # matches a precomposed "é" and a span never cuts the accent off its letter.
        j = i + 1
        while j < n and unicodedata.combining(text[j]):
            j += 1
        for c in unicodedata.normalize("NFKC", text[i:j]):
            for c in REPLACE.get(c, c).lower():
                if c in DROP:
                    continue
                if c.isspace():
                    if space:
                        continue
                    c, space = " ", True
                else:
                    space = False
                chars.append(c)
                starts.append(i)
                ends.append(j)
        i = j
    if chars and chars[-1] == " ":
        chars.pop()
        starts.pop()
        ends.pop()
    return "".join(chars), starts, ends


def normalize(text):
    """Return (normalized, index) where index[i] is the position in text of normalized char i."""
    norm, starts, _ = _normalize(text)
    return norm, starts


def find_span(text, quote):
    """(start, end) of quote in the original text, or None."""
    norm_text, starts, ends = _normalize(text or "")
    norm_quote = normalize(quote or "")[0]
    if not norm_quote:
        return None
    pos = norm_text.find(norm_quote)
    if pos < 0:
        return None
    return starts[pos], ends[pos + len(norm_quote) - 1]


def verify_flags(ai_flags, pages, rules_by_key):
    """Apply each rule's quote_policy. Returns (kept flags, number dropped)."""
    texts = {p["page"]: p["text"] for p in pages}
    kept, dropped = [], 0
    for f in ai_flags:
        rule = rules_by_key.get(f["rule_key"])
        if rule is None:
            dropped += 1
            continue
        quote = (f.get("quote") or "").strip()
        page = f.get("page")
        found = False
        if quote:
            order = sorted(texts, key=lambda p: p != page)  # the stated page first
            hit = next((p for p in order if find_span(texts[p], quote)), None)
            if hit is not None:
                page, found = hit, True
        if not found:
            if rule["quote_policy"] == "required":
                dropped += 1
                continue
            if rule["quote_policy"] == "optional":
                quote = ""
        kept.append({
            "rule_version_id": rule["id"], "source": "ai", "page": page if page in texts else None,
            "quote": quote or None, "quote_verified": found,
            "explanation": f["explanation"], "suggested_fix": f["suggested_fix"],
        })
    return kept, dropped
