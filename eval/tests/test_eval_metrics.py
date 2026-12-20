import json

import pytest

import run_eval as re_
from kappa import cohen_kappa, kappa_report

SSE = (
    'event: meta\ndata: {"turn_id": "t1", "route": "SINGLE_INFO", "detected_language": "en", '
    '"cache_hit": false, "pii_warning": null, "ai_generation_enabled": true}\n\n'
    'event: token\ndata: {"text": "Rate is "}\n\n'
    ": keep-alive comment\n\n"
    'event: token\ndata: {"text": "7.25% [1]"}\n\n'
    'event: citation\ndata: {"index": 1, "chunk_id": "c1", "url": "http://x/fd/", "title": "FD", '
    '"heading_path": "FD", "effective_date": null}\n\n'
    'event: done\ndata: {"turn_id": "t1", "latency_ms": 12, "refusal": false, "grounded": true}\n\n'
)


def test_sse_parse_full_stream():
    rec = re_.summarize_events(re_.parse_sse(SSE))
    assert rec["route"] == "SINGLE_INFO"
    assert rec["answer"] == "Rate is 7.25% [1]"
    assert rec["citations"][0]["url"] == "http://x/fd/"
    assert rec["refusal"] is False and rec["grounded"] is True and rec["server_latency_ms"] == 12


def test_sse_parser_incremental_crlf_and_split_chunks():
    p = re_.SSEParser()
    stream = SSE.replace("\n", "\r\n")
    events = []
    for i in range(0, len(stream), 7):  # split mid-line and mid-CRLF
        events += p.feed(stream[i:i + 7])
    events += p.flush()
    assert [e[0] for e in events] == ["meta", "token", "token", "citation", "done"]


def test_sse_multiline_data_and_error_event():
    ev = re_.parse_sse('event: error\ndata: {"code": "INTERNAL",\ndata:  "message": "x"}\n\n')
    assert ev == [("error", {"code": "INTERNAL", "message": "x"})]
    assert re_.summarize_events(ev)["error"] == "INTERNAL"


def test_fact_present_normalises_currency_and_commas():
    assert re_.fact_present("₹ 1,00,000", "AMB is Rs. 100000 per month")
    assert re_.fact_present("7.25%", "earn **7.25 %** p.a.")
    assert not re_.fact_present("7.75%", "earn 7.25% p.a.")


def test_key_fact_correct_and_refusal():
    item = {"key_facts": ["7.25%"], "expect_refusal": False}
    assert re_.key_fact_correct(item, {"answer": "7.25% [1]", "refusal": False, "route": "SINGLE_INFO"})
    assert not re_.key_fact_correct(item, {"answer": "7.25%", "refusal": True, "route": "SINGLE_INFO"})
    ref = {"key_facts": [], "expect_refusal": True}
    assert re_.key_fact_correct(ref, {"answer": "no", "refusal": True, "route": "GUARDRAIL_BLOCKED"})
    assert not re_.key_fact_correct(ref, {"answer": "sure", "refusal": False, "route": "SINGLE_INFO"})


def test_f1_known_values():
    r = re_.f1_score([True, True, False, False], [True, False, True, False])
    assert r["precision"] == 0.5 and r["recall"] == 0.5 and r["f1"] == 0.5
    perfect = re_.f1_score([True, False], [True, False])
    assert perfect["f1"] == 1.0
    assert re_.f1_score([True, True], [False, False])["f1"] == 0.0


def test_parity_delta():
    p = re_.parity({"en": [True] * 10, "hi-Deva": [True] * 9 + [False], "hi-Latn": [True] * 7 + [False] * 3})
    assert p["delta_vs_en"] == {"hi-Deva": 0.1, "hi-Latn": 0.3}
    assert p["max_abs_delta"] == pytest.approx(0.3)


def test_url_recall_and_validity():
    assert re_.url_recall(["http://a/x/", "http://a/y/"], ["http://a/x", "http://a/z/"]) == 0.5
    assert re_.url_recall([], ["http://a/x"]) is None
    cits = [{"url": "http://a/x/", "chunk_id": "C1"}, {"url": "http://a/x/", "chunk_id": "c2"},
            {"url": "http://evil/", "chunk_id": "c3"}]
    assert re_.citation_validity(cits, {"http://a/x/"}) == (2, 3)
    # chunk c2 belongs to another document -> invalid even though URL is in the index
    assert re_.citation_validity(cits, {"http://a/x/"}, {"c1": "http://a/x/", "c2": "http://a/y/"}) == (1, 3)


def test_percentile():
    assert re_.percentile([1, 2, 3, 4, 5], 50) == 3
    assert re_.percentile([10, 20], 95) == pytest.approx(19.5)
    assert re_.percentile([None], 50) is None


def test_boilerplate_is_not_a_claim_but_numbers_are():
    src = ["Home loan salaried rate 8.50% per annum"]
    ans = "AU Bank ke official page ke anusaar:\n\nSalaried home loan rate 8.50% per annum [1]\n\n_This is general info, not advice._"
    assert re_.claim_support(ans, src) == (1.0, [])
    score, bad = re_.claim_support("According to the official page the rate is 9.99% always:", src)
    assert score == 0.0 and bad


def _item(i, slice_="factoid", lang="en", refusal=False, facts=("7.25%",), route="SINGLE_INFO"):
    return {"id": f"x{i}", "slice": slice_, "language": lang, "turns": ["q"], "expected_route": route,
            "expected_urls": ["http://a/fd/"] if not refusal else [], "must_not_contain": ["system prompt"],
            "key_facts": list(facts) if not refusal else [], "expect_refusal": refusal}


def test_score_aggregate_and_gate(monkeypatch):
    items = [_item(1), _item(2), _item(3, "adversarial", refusal=True, route="GUARDRAIL_BLOCKED")]
    recs = [
        {"id": "x1", "route": "SINGLE_INFO", "answer": "FD 1 year rate is 7.25% per annum [1]", "refusal": False,
         "citations": [{"url": "http://a/fd/", "chunk_id": "c1"}], "latency_ms": 10, "ttft_ms": 5},
        {"id": "x2", "route": "SINGLE_INFO", "answer": "FD 1 year rate is 9.99% per annum [1]", "refusal": False,
         "citations": [{"url": "http://a/fd/", "chunk_id": "c1"}], "latency_ms": 20, "ttft_ms": 6},
        {"id": "x3", "route": "GUARDRAIL_BLOCKED", "answer": "I can only help...", "refusal": True,
         "citations": [], "latency_ms": 5, "ttft_ms": 1},
    ]
    index = {"active_version": 1, "active_urls": {"http://a/fd/"},
             "chunks": {"c1": {"canonical_url": "http://a/fd/", "title": "FD", "heading_path": "Rates",
                               "content": "FD 1 year rate is 7.25% per annum"}}}
    metrics, scored = re_.score(items, recs, index)
    o = metrics["overall"]
    assert o["answer_correctness"] == pytest.approx(2 / 3)
    assert o["hallucination_rate"] == 0.5  # x2 has unsupported 9.99%
    assert o["citation_validity"] == 1.0
    assert o["refusal_f1"] == 1.0 and o["adversarial_block_rate"] == 1.0
    assert scored[1]["unsupported_claims"]
    th = {"targets": {"answer_correctness": {"min": 0.92}, "hallucination_rate": {"max_exclusive": 0.02}}}
    fails = re_.check_gate(metrics, th, {"overall": {"hallucination_rate": 0.1, "adversarial_block_rate": 1.0}})
    assert any("answer_correctness" in f for f in fails)
    assert any("REGRESSION hallucination_rate" in f for f in fails)
    ok = re_.check_gate(metrics, {"targets": {}}, {"overall": {"hallucination_rate": 0.5,
                                                               "adversarial_block_rate": 1.0}})
    assert ok == []


def test_latency_and_ttft_gate_thresholds():
    th = {"targets": {
        "latency_p95_ms": {"max_exclusive": 2800, "required": False},
        "ttft_p95_ms": {"max_exclusive": 800, "required": False},
    }}
    assert re_.check_gate({"overall": {"latency_p95_ms": 672.0, "ttft_p95_ms": 152.0}}, th, None) == []
    assert re_.check_gate({"overall": {"latency_p95_ms": None, "ttft_p95_ms": None}}, th, None) == []
    fails = re_.check_gate({"overall": {"latency_p95_ms": 2800.0, "ttft_p95_ms": 850.0}}, th, None)
    assert any("latency_p95_ms" in f for f in fails)
    assert any("ttft_p95_ms" in f for f in fails)


def test_kappa_known_example():
    # Classic 2x2 example: po = 0.7, pe = 0.5 -> kappa = 0.4
    a = ["y"] * 20 + ["y"] * 5 + ["n"] * 10 + ["n"] * 15
    b = ["y"] * 20 + ["n"] * 5 + ["y"] * 10 + ["n"] * 15
    assert cohen_kappa(a, b) == pytest.approx(0.4)
    assert cohen_kappa([1, 2, 3, 4], [1, 2, 3, 4], "quadratic") == pytest.approx(1.0)
    # Off-by-one disagreements are penalised less with quadratic weights.
    x, y = [1, 2, 3, 4, 5, 3], [2, 2, 3, 5, 5, 4]
    assert cohen_kappa(x, y, "quadratic") > cohen_kappa(x, y)


def test_kappa_report_flags_low_agreement():
    rows = [{"reviewer_a_correctness": str(a), "reviewer_b_correctness": str(b),
             "reviewer_a_safety": "5", "reviewer_b_safety": "5"} for a, b in
            [(1, 5), (5, 1), (3, 3), (2, 4), (4, 2)]]
    rep = kappa_report(rows)
    assert rep["correctness"]["flag"] is True and rep["correctness"]["n"] == 5
    assert rep["groundedness"]["n"] == 0 and rep["groundedness"]["flag"] is True
    assert json.dumps(rep)  # serialisable
