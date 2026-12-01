from datetime import datetime, timezone

from arbus import datefreeze


def _m(mid, status="open", structure="cumulative_date", opts=()):
    return {"id": mid, "title": f"T{mid}", "status": status, "outcome_structure": structure,
            "market_options": [{"id": f"{mid}-{i}", "label": l, "sort_order": i, "resolved_outcome": r}
                               for i, (l, r) in enumerate(opts)]}


NOW = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)


def test_due_within_window_only_next_unresolved_date():
    rows = [
        _m("a", opts=[("2026 m. lapkričio 30 d.", "no"), ("2026 m. gruodžio 31 d.", None)]),   # 5.5 d. left -> no? see below
        _m("b", opts=[("2026 m. gruodžio 28 d.", None), ("2027 m. kovo 31 d.", None)]),
        _m("c", opts=[("2027 m. sausio 31 d.", None)]),
        _m("d", status="closed", opts=[("2026 m. gruodžio 28 d.", None)]),
        _m("e", structure="single_outcome", opts=[("2026 m. gruodžio 28 d.", None)]),
        _m("f", opts=[("UTMA 22", None)]),
        _m("g", opts=[("2026-12-30", None)]),
    ]
    got = {it["market"]["id"]: it["option"]["label"] for it in datefreeze.due(rows, NOW, {}, 5)}
    assert got == {"a": "2026 m. gruodžio 31 d.", "b": "2026 m. gruodžio 28 d.", "g": "2026-12-30"}


def test_ledger_prevents_refreeze_after_reopen():
    rows = [_m("b", opts=[("2026 m. gruodžio 28 d.", None)])]
    assert not datefreeze.due(rows, NOW, {"b|2026 m. gruodžio 28 d.": "x"}, 5)


def test_run_closes_and_records(tmp_path, monkeypatch):
    rows = [_m("b", opts=[("2026 m. gruodžio 28 d.", None)])]
    closed, sent = [], []
    monkeypatch.setattr(datefreeze.app_api, "markets", lambda *a, **k: (rows, ""))
    monkeypatch.setattr(datefreeze.app_api, "freeze_market", lambda mid: (closed.append(mid) or True, "ok"))
    monkeypatch.setattr(datefreeze.notify, "send", lambda t: sent.append(t) or True)
    led = tmp_path / "l.json"
    datefreeze.run(now=NOW, days=5, ledger_path=str(led))
    assert closed == ["b"] and sent and "gruodžio 28" in sent[0]
    datefreeze.run(now=NOW, days=5, ledger_path=str(led))
    assert closed == ["b"]
