"""The live runner collects per-turn evidence, independently of business scoring."""
import pytest

from scripts.p2_live_deepseek import observe_turn, request_for, stream_matches


def test_all_published_cards_match_once_including_failed_reads():
    ids = dict(request_id="req", session_id="s", turn_id="t")
    body = dict(session_id="s")
    cards = [dict(result_id="a", status="unavailable"), dict(result_id="b", status="ok")]
    start = dict(**ids, type="start", contract_version=2)
    a, b = [dict(**ids, type="result", output=card) for card in cards]
    data = dict(session_id="s", turn_id="t", contract_version=2, outputs=cards)
    final = dict(**ids, type="final", meta=dict(request_id="req"), data=data)
    assert stream_matches([start, b, a, final], body, "req")
    for results in ([b], [a, b, b], [a, b, dict(b, output=dict(result_id="c"))],
                    [a, dict(b, output=dict(cards[1], answer="changed"))]):
        assert not stream_matches([start, *results, final], body, "req")
    assert not stream_matches([start, a, b, final], body, "other")


def collect(stages=(), case=None, cards=None, history=None, local=0, read_ids=()):
    case = dict(question="q", **(case or {}))
    prior = history or []
    row = dict(request=request_for(case, "s", prior), stream_ok=True, persisted=True, meta=dict(mode="real"),
               calls=[dict(stage=s, model="deepseek-flash", finish="stop") for s in stages],
               data=dict(status="boundary", outputs=cards or [],
                         read_log=[dict(engine="mysql", read_id=r) for r in read_ids],
                         usage=dict(calls=len(stages), stages=list(stages), reads=len(read_ids))))
    return observe_turn(row, case, prior, local, "offline")


def test_model_evidence_is_per_turn_and_does_not_assert_a_business_verdict():
    case = dict(required_stages=["main", "data_plan", "main"])
    assert collect(["main", "data_plan"], case)["missing_stages"] == ["main"]
    result = collect(["main", "data_plan", "main"], case)
    assert result["collection_ok"] and result["status"] == "boundary"
    assert not collect()["collection_ok"]
    assert not collect(["main"], local=1)["collection_ok"]
    assert not collect(["main"], cards=[dict(evidence=[dict(mode="placeholder")])])["collection_ok"]
    assert not collect(["main"], cards=[dict(result_id="a", facts=dict(data_fallback={"kind": "baseline"}))])["collection_ok"]


def test_successful_cards_need_sources_and_physical_read_ids_must_be_unique():
    card = dict(status="ok", result_id="a")
    assert not collect(["main"], cards=[card], read_ids=["r1"])["collection_ok"]
    card["sources"] = [dict(mode="real")]
    assert collect(["main"], cards=[card], read_ids=["r1"])["collection_ok"]
    assert not collect(["main"], cards=[card], read_ids=["r1", "r1"])["collection_ok"]


@pytest.mark.parametrize("kind", ["resume", "followup"])
def test_confirmations_follow_browser_identity_and_reuse_requires_a_prior_card(kind):
    history = [dict(turn_id="t", outputs=[dict(result_id="a", status="ok")])]
    case = {kind: "choice"}
    body = request_for(dict(question="q", **case), "s", history)
    assert ("client_turn_id" in body) == (kind == "followup")
    result = collect(case=case, history=history)
    assert result["collection_ok"] and result["model_path"] == kind and not result["deepseek"]
    reused = [dict(facts=dict(reused_from=dict(turn_id="t", result_id="a")))]
    assert collect(cards=reused, history=history)["model_path"] == "history_reuse"
    assert not collect(cards=reused)["collection_ok"]
