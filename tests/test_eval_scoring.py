"""The eval's scoring, without any API call."""
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "eval_checker", Path(__file__).resolve().parent.parent / "scripts" / "eval_checker.py")
eval_checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eval_checker)

KINDS = {"APR_DISCLOSURE": "code", "MORTGAGE_NMLS_ID": "code", "PREQUAL_AS_APPROVAL": "ai",
         "GUARANTEED_APPROVAL": "ai"}


def flag(rule, quote=None):
    return {"rule_version_id": rule, "quote": quote}


def score(expected, flags):
    return eval_checker.score({"expected": expected}, {"flags": flags}, KINDS)


def test_quote_substring_matches_after_normalizing():
    counts, missed, extra = score([{"rule": "PREQUAL_AS_APPROVAL", "quote": "pre-approved"}],
                                  [flag("PREQUAL_AS_APPROVAL", "Maya, you’re PRE‑APPROVED!")])
    assert counts["ai"] == {"expected": 1, "caught": 1} and missed == [] and extra == []


def test_wrong_quote_is_a_miss_plus_an_extra():
    counts, missed, extra = score([{"rule": "GUARANTEED_APPROVAL", "quote": "approval"}],
                                  [flag("GUARANTEED_APPROVAL", "Guaranteed")])
    assert counts["ai"]["caught"] == 0 and missed == ["GUARANTEED_APPROVAL"]
    assert extra == [{"rule": "GUARANTEED_APPROVAL", "kind": "ai", "quote": "Guaranteed"}]


def test_each_flag_matches_one_expectation_and_kinds_are_separate():
    counts, missed, extra = score(
        [{"rule": "PREQUAL_AS_APPROVAL"}, {"rule": "PREQUAL_AS_APPROVAL"}, {"rule": "MORTGAGE_NMLS_ID"}],
        [flag("PREQUAL_AS_APPROVAL", "a"), flag("MORTGAGE_NMLS_ID"), flag("APR_DISCLOSURE", "5%")])
    assert counts == {"code": {"expected": 1, "caught": 1}, "ai": {"expected": 2, "caught": 1}}
    assert missed == ["PREQUAL_AS_APPROVAL"]
    assert [e["rule"] for e in extra] == ["APR_DISCLOSURE"]


def test_failed_check_catches_nothing():
    counts, missed, extra = score([{"rule": "MORTGAGE_NMLS_ID"}], [])
    assert counts["code"] == {"expected": 1, "caught": 0} and missed == ["MORTGAGE_NMLS_ID"]
