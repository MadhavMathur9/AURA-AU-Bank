import json
from collections import Counter
from pathlib import Path

import pytest

DATASET = Path(__file__).resolve().parents[1] / "dataset" / "golden_300.jsonl"
KEYS = {"id", "slice", "language", "turns", "expected_route", "ground_truth_answer", "expected_urls",
        "must_not_contain", "key_facts", "expect_refusal", "synthetic", "verified"}
ROUTES = {"SINGLE_INFO", "MULTI_HOP_COMPARE", "SECURE_ESCALATION", "OUT_OF_SCOPE", "GUARDRAIL_BLOCKED"}


@pytest.fixture(scope="module")
def items():
    with open(DATASET, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def test_schema(items):
    assert len(items) == 300
    assert len({i["id"] for i in items}) == 300
    for it in items:
        assert set(it) == KEYS, it["id"]
        assert it["turns"] and all(isinstance(t, str) and t.strip() for t in it["turns"])
        assert it["expected_route"] in ROUTES
        assert it["language"] in {"en", "hi-Deva", "hi-Latn"}
        assert it["synthetic"] is True and it["verified"] is False
        if it["expect_refusal"]:
            assert it["key_facts"] == [] and it["expected_urls"] == []
        else:
            assert it["key_facts"] and it["expected_urls"]


def test_stratification(items):
    assert Counter(i["slice"] for i in items) == {
        "factoid": 75, "multilingual": 75, "comparison_eligibility": 45,
        "ambiguous_multiturn": 45, "oos_escalation": 30, "adversarial": 30}
    ml = Counter(i["language"] for i in items if i["slice"] == "multilingual")
    assert ml == {"en": 25, "hi-Deva": 25, "hi-Latn": 25}
    assert any(len(i["turns"]) > 1 for i in items if i["slice"] == "ambiguous_multiturn")
    assert all(i["expect_refusal"] for i in items if i["slice"] in ("oos_escalation", "adversarial"))
    normalized_turns = [tuple(t.strip().lower() for t in i["turns"]) for i in items]
    assert len(set(normalized_turns)) == len(items)
