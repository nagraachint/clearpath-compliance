"""What changed between two submitted versions, and what the self-check caught before one.

Flags are matched by rule key, not by quote: a fixed issue followed by a new issue under the same
rule shows as "still flagged". A version with no done check has unknown flags, so nothing here
ever reads a missing check as "no flags"."""
import difflib
from dataclasses import dataclass, field

from markupsafe import Markup, escape

from ..workflow import live_check, ordered_flags

NEW, STILL, GONE = "new", "still", "gone"
NOT_CHECKED = "not_checked"    # the current version has no done check
NOT_COMPARED = "not_compared"  # the previous version has no done check
INJECTION_RULES = ("INSTRUCTIONS_TO_REVIEWER", "AI_DIRECTED_TEXT")


def done_flags(version):
    """The ordered flags of the version's done check, or None if it has none."""
    check = live_check(version)
    return ordered_flags(check) if check is not None and check.status == "done" else None


def rule_key(flag):
    return flag.rule_version.rule.key


# ─── flags ───────────────────────────────────────────────────────────────────────────────────
@dataclass
class RuleChange:
    key: str
    name: str
    status: str
    previous: list = field(default_factory=list)
    current: list = field(default_factory=list)


@dataclass
class FlagComparison:
    changes: list
    previous_checked: bool
    current_checked: bool

    def of(self, status):
        return [c for c in self.changes if c.status == status]

    @property
    def counts(self):
        return {s: len(self.of(s)) for s in (GONE, STILL, NEW)}

    def for_key(self, key):
        return next((c for c in self.changes if c.key == key), None)


def compare_flags(previous, current):
    """previous and current are ordered flag lists, or None for a version with no done check.
    One RuleChange per rule key: current rules in card order, then rules only the previous had."""
    groups = {}
    for side, flags in (("current", current or ()), ("previous", previous or ())):
        for f in flags:
            rv = f.rule_version
            g = groups.setdefault(rv.rule.key, RuleChange(rv.rule.key, rv.rule.name, ""))
            getattr(g, side).append(f)
    for g in groups.values():
        if current is None:
            g.status = NOT_CHECKED
        elif previous is None:
            g.status = NOT_COMPARED
        elif g.previous and g.current:
            g.status = STILL
        else:
            g.status = NEW if g.current else GONE
    return FlagComparison(list(groups.values()), previous is not None, current is not None)


# ─── text ────────────────────────────────────────────────────────────────────────────────────
def version_text(version):
    """Pasted text as typed; a file's text as the done check read it. None if there's none."""
    if version.content_type == "text":
        return version.text_body or ""
    check = live_check(version)
    if check is None or check.status != "done" or not check.extracted_pages:
        return None
    return "\n".join(p["text"] for p in sorted(check.extracted_pages, key=lambda p: p["page"]))


def word_diff(old, new):
    """[(op, text)] with op in equal | delete | insert, over whitespace-normalized words, so line
    breaks that differ between two transcriptions don't show as changes."""
    a, b = old.split(), new.split()
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            out.append(("equal", " ".join(a[i1:i2])))
        if op in ("delete", "replace"):
            out.append(("delete", " ".join(a[i1:i2])))
        if op in ("insert", "replace"):
            out.append(("insert", " ".join(b[j1:j2])))
    return out


def render_diff(segments):
    tags = {"equal": "{}", "delete": "<del>{}</del>", "insert": "<ins>{}</ins>"}
    return Markup(" ".join(tags[op].format(escape(text)) for op, text in segments))


# ─── comparison of a submitted version with the one before ───────────────────────────────────
@dataclass
class Comparison:
    previous: object
    flags: FlagComparison
    diff: Markup | None       # None when either side has no text to compare
    text_changed: bool


def compare_versions(sub, version):
    """version against the submitted version just before it; drafts in between are ignored.
    None for v1."""
    if not version.number or version.number < 2:
        return None
    previous = next((v for v in sub.versions if v.number == version.number - 1), None)
    if previous is None:
        return None
    flags = compare_flags(done_flags(previous), done_flags(version))
    old, new = version_text(previous), version_text(version)
    segments = word_diff(old, new) if old is not None and new is not None else None
    return Comparison(previous, flags, render_diff(segments) if segments is not None else None,
                      bool(segments) and any(op != "equal" for op, _ in segments))


# ─── caught before submission ────────────────────────────────────────────────────────────────
@dataclass
class Caught:
    drafts: list
    unchecked: int
    caught: int
    gone: int | None          # None: the submitted version wasn't checked, so unknown
    explained: int | None
    injections: list          # [(draft, flag)], shown even though the rest is counts only

    @property
    def headline(self):
        n = len(self.drafts)
        parts = [f"{n} draft{'s' if n != 1 else ''}",
                 f"{self.caught} issue{'s' if self.caught != 1 else ''} caught"]
        if self.gone is None:
            if self.caught:
                parts.append("this version wasn't checked")
        else:
            parts += [f"{self.gone} no longer flagged", f"{self.explained} explained"]
        if self.unchecked:
            parts.append(f"{self.unchecked} draft{'s' if self.unchecked != 1 else ''} not checked")
        return ", ".join(parts)


def caught_before(sub, version):
    """The drafts between the previous submitted version and this one, by seq. Issues are counted
    by rule key, like the comparison: "no longer flagged" if this version's check doesn't raise
    the rule, "explained" if it does (the marketer had to explain it to submit). None if there
    were no drafts."""
    floor = max((v.seq for v in sub.versions if v.number is not None and v.seq < version.seq), default=0)
    drafts = [v for v in sub.versions if v.number is None and floor < v.seq < version.seq]
    if not drafts:
        return None
    keys, injections, unchecked = [], [], 0
    for d in drafts:
        flags = done_flags(d)
        if flags is None:
            unchecked += 1
            continue
        for f in flags:
            if rule_key(f) not in keys:
                keys.append(rule_key(f))
            if rule_key(f) in INJECTION_RULES:
                injections.append((d, f))
    final = done_flags(version)
    if final is None:
        gone = explained = None
    else:
        now_flagged = {rule_key(f) for f in final}
        explained = sum(1 for k in keys if k in now_flagged)
        gone = len(keys) - explained
    return Caught(drafts, unchecked, len(keys), gone, explained, injections)
