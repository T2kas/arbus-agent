from arbus import manual_resolve as mr


def _market(**kw):
    return {"id": "m1", "title": "T?", "status": "open", "outcome_structure": "single_outcome",
            "market_options": [
                {"id": "a", "label": "Taip", "probability": 17, "resolved_outcome": None},
                {"id": "b", "label": "Ne", "probability": 83, "resolved_outcome": None},
                {"id": "c", "label": "Sena", "probability": 0, "resolved_outcome": "no"}], **kw}


def _plan(prices, **kw):
    return mr.plan([{"market_id": "m1", "title": "T?", "reprice": prices}], [_market(**kw)])


def test_reprice_sends_open_option_ids(monkeypatch):
    actions, errors = _plan({"Taip": 1, "Ne": 99})
    assert not errors
    sent = {}
    monkeypatch.setattr(mr.app_api, "reprice_market",
                        lambda mid, p: sent.update({mid: p}) or (True, ""))
    assert mr.execute(actions[0])[0]
    assert sent == {"m1": {"a": 1, "b": 99}}
    assert "Taip 17→1" in mr._describe(actions[0])


def test_reprice_rejects_bad_input():
    assert _plan({"Taip": 1, "Ne": 90})[1]              # not 100
    assert _plan({"Taip": 100})[1]                      # option missing
    assert _plan({"Taip": 0, "Ne": 100})[1]             # out of bounds
    assert _plan({"Taip": 1, "Ne": 99}, outcome_structure="cumulative_date")[1]


def test_reprice_skips_closed_market():
    actions, errors = _plan({"Taip": 1, "Ne": 99}, status="closed")
    assert not errors and actions[0]["kind"] == "skip"
