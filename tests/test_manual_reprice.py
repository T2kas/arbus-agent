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


def _move(when, **kw):
    return mr.plan([{"market_id": "m1", "title": "T?", "closes_at": when}], [_market(**kw)])


def test_closes_at_changes_only_the_close_time(monkeypatch):
    row = {"subtitle": "s", "rules": "r", "context": "c", "category": "k", "liquidity": 5000,
           "image_url": "i", "closes_at": "2026-12-31T21:59:00+00:00"}
    actions, errors = _move("2099-12-31T23:59:00+02:00", **row)
    assert not errors
    sent = {}
    monkeypatch.setattr(mr.app_api.config, "ARBUS_WRITE_KEY", "x")
    monkeypatch.setattr(mr.app_api, "_rpc", lambda name, p, key=None: (sent.update(p), ([], ""))[1])
    assert mr.execute(actions[0])[0]
    assert sent["p_closes_at"] == "2099-12-31T23:59:00+02:00"
    assert (sent["p_rules"], sent["p_context"], sent["p_subtitle"], sent["p_liquidity"]) == ("r", "c", "s", 5000)


def test_closes_at_rejects_past_or_naive_times():
    assert _move("2020-01-01T00:00:00+02:00")[1]
    assert _move("2099-01-01T00:00:00")[1]
    assert _move("rytoj")[1]
