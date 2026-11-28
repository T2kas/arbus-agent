"""Reviewed market batches: validation, duplicate-skip, and the October 2026 file."""

import json
from datetime import datetime, timezone

from arbus import batch_create, fuel, resolvers, weather

NOW = datetime(2026, 10, 2, 12, tzinfo=timezone.utc)


def _spec(**kw):
    s = {"title": "Ar X?", "subtitle": "s", "category": "kita",
         "image_url": "https://img/x.jpg", "liquidity": 150000, "rules": "r",
         "context": "c", "closes_at": "2026-10-31T23:59:00+02:00",
         "options": [{"label": "Taip", "probability": 60},
                     {"label": "Ne", "probability": 40}]}
    s.update(kw)
    return s


def test_valid_spec_passes():
    assert batch_create.validate(_spec(), NOW) == []


def test_validation_catches_mistakes():
    assert batch_create.validate(_spec(options=[{"label": "A", "probability": 60},
                                                {"label": "B", "probability": 30}]), NOW)
    assert batch_create.validate(_spec(options=[{"label": "A", "probability": 100},
                                                {"label": "B", "probability": 0}]), NOW)
    assert batch_create.validate(_spec(closes_at="2026-09-30T23:59:00+03:00"), NOW)
    assert batch_create.validate(_spec(closes_at="2026-10-31T23:59:00"), NOW)  # no tz
    assert batch_create.validate(_spec(image_url="http://x"), NOW)
    assert batch_create.validate(_spec(options=[{"label": "A", "probability": 50},
                                                {"label": "A", "probability": 50}]), NOW)


def test_existing_titles_ignore_resolved():
    rows = [{"title": "Ar X?", "status": "open"}, {"title": "Ar Y?", "status": "resolved"}]
    assert batch_create.existing_titles(rows) == {"Ar X?"}


def test_dry_run_skips_existing_and_writes_nothing(monkeypatch, tmp_path):
    f = tmp_path / "b.json"
    f.write_text(json.dumps([_spec(title="Ar X?"), _spec(title="Ar Z?")]), "utf-8")
    monkeypatch.setattr(batch_create.app_api, "markets",
                        lambda n: ([{"title": "Ar X?", "status": "open"}], ""))
    monkeypatch.setattr(batch_create.app_api, "create_market",
                        lambda s: (_ for _ in ()).throw(AssertionError("no writes")))
    monkeypatch.setattr(batch_create, "validate", lambda s, now=None: [])
    reports, err = batch_create.run(str(f), dry_run=True, alert=False)
    assert err == ""
    assert [r["status"] for r in reports] == ["skipped", "would-create"]


def test_invalid_batch_creates_nothing(monkeypatch, tmp_path):
    f = tmp_path / "b.json"
    f.write_text(json.dumps([_spec(), _spec(title="Ar bad?", options=[])]), "utf-8")
    monkeypatch.setattr(batch_create.app_api, "create_market",
                        lambda s: (_ for _ in ()).throw(AssertionError("no writes")))
    reports, err = batch_create.run(str(f), dry_run=False, alert=False)
    assert reports == [] and "invalid" in err


# ── the reviewed October 2026 batch ──────────────────────────────────────────

def _october():
    return json.load(open("markets/2026-10.json", encoding="utf-8"))


def test_october_batch_is_valid():
    specs = _october()
    assert len(specs) == 7
    for s in specs:
        assert batch_create.validate(s, NOW) == [], s["title"]


def test_october_film_market_is_read_as_october_monthly_and_matches_lkc_titles():
    film = next(s for s in _october() if "filmas" in s["title"])
    assert resolvers._cinema_period(film["title"], film["rules"]) == ("monthly", 2026, 10)
    opts = [{"id": str(i), "label": o["label"]} for i, o in enumerate(film["options"])]
    # LKC's own title strings (from the weekly report) must map to the right option
    for lkc, want in [("(Ne)Tobuli melagiai (Perfect Strangers)", "„(Ne)tobuli melagiai“"),
                      ("Žvėries širdis (Heart of The Beast, The)", "„Žvėries širdis“"),
                      ("Absoliutus blogis (Resident Evil)", "„Absoliutus blogis“"),
                      ("Aviukas Šonas ir baimės pilnos kelnės (Shaun the Sheep: The Beast "
                       "of Mossy Bottom)", "„Aviukas Šonas ir baimės pilnos kelnės“"),
                      ("Digeris (Digger)", "„Digeris“"),
                      ("Tulpiniai. Lemtinga klaida", "„Tulpiniai. Lemtinga klaida“"),
                      ("Street Fighter", "Kitas filmas")]:
        opt, _kind = weather.match_cinema_option(lkc, opts)
        assert opt["label"] == want, lkc


def test_october_non_film_markets_are_not_touched_by_auto_resolvers():
    for s in _october():
        if "filmas" in s["title"]:
            continue
        m = {"title": s["title"], "rules": s["rules"],
             "market_options": [{"id": str(i), "label": o["label"]}
                                for i, o in enumerate(s["options"])]}
        assert resolvers._cinema_period(s["title"], s["rules"]) is None
        assert resolvers._agata_target(s["title"], s["rules"]) is None
        assert fuel.fuel_target(m) is None
        assert weather._sports_league(s["rules"]) is None


def _multi(**kw):
    return _spec(options=[{"label": "A", "probability": 70},
                          {"label": "B", "probability": 55},
                          {"label": "C", "probability": 20}],
                 outcome_structure="multi_winner", **kw)


def test_multi_winner_does_not_need_sum_100():
    assert batch_create.validate(_multi(), NOW) == []          # 70+55+20 = 145, fine


def test_structure_rules():
    two = _spec(outcome_structure="multi_winner")              # only 2 options
    assert any("at least 3" in e for e in batch_create.validate(two, NOW))
    assert batch_create.validate(_spec(outcome_structure="bogus"), NOW)
    bad_dates = dict(_multi(), outcome_structure="cumulative_date")    # 70, 55, 20 decreases
    assert any("must not decrease" in e for e in batch_create.validate(bad_dates, NOW))
    single_bad = dict(_multi(), outcome_structure="single_outcome")    # sums to 145
    assert any("sum" in e for e in batch_create.validate(single_bad, NOW))


def test_multi_winner_market_gets_its_structure_set(monkeypatch, tmp_path):
    f = tmp_path / "b.json"
    f.write_text(json.dumps([_multi(title="Ar Q?")]), "utf-8")
    calls = []
    monkeypatch.setattr(batch_create.app_api, "markets", lambda n: ([], ""))
    monkeypatch.setattr(batch_create.app_api, "create_market", lambda s: (True, "mkt-1"))
    monkeypatch.setattr(batch_create.app_api, "set_market_structure",
                        lambda mid, st: (calls.append((mid, st)), (True, st))[1])
    monkeypatch.setattr(batch_create, "validate", lambda s, now=None: [])
    reports, err = batch_create.run(str(f), dry_run=False, alert=False)
    assert err == "" and reports[0]["status"] == "created"
    assert calls == [("mkt-1", "multi_winner")]


def test_structure_failure_is_reported_not_hidden(monkeypatch, tmp_path):
    f = tmp_path / "b.json"
    f.write_text(json.dumps([_multi(title="Ar Q?")]), "utf-8")
    monkeypatch.setattr(batch_create.app_api, "markets", lambda n: ([], ""))
    monkeypatch.setattr(batch_create.app_api, "create_market", lambda s: (True, "mkt-1"))
    monkeypatch.setattr(batch_create.app_api, "set_market_structure",
                        lambda mid, st: (False, "PGRST202"))
    monkeypatch.setattr(batch_create, "validate", lambda s, now=None: [])
    reports, _ = batch_create.run(str(f), dry_run=False, alert=False)
    assert reports[0]["status"] == "error" and "FAILED" in reports[0]["detail"]


def test_missing_id_is_looked_up_by_title(monkeypatch, tmp_path):
    f = tmp_path / "b.json"
    f.write_text(json.dumps([_multi(title="Ar Q?")]), "utf-8")
    calls, made = [], []
    monkeypatch.setattr(batch_create.app_api, "markets",
                        lambda n: ([{"id": "mkt-9", "title": "Ar Q?", "status": "open"}]
                                   if made else [], ""))
    monkeypatch.setattr(batch_create.app_api, "create_market",
                        lambda s: (made.append(1), (True, "ok"))[1])
    monkeypatch.setattr(batch_create.app_api, "set_market_structure",
                        lambda mid, st: (calls.append((mid, st)), (True, st))[1])
    monkeypatch.setattr(batch_create, "validate", lambda s, now=None: [])
    reports, _ = batch_create.run(str(f), dry_run=False, alert=False)
    assert reports[0]["status"] == "created" and calls == [("mkt-9", "multi_winner")]


def test_rerun_fixes_structure_of_existing_market(monkeypatch, tmp_path):
    f = tmp_path / "b.json"
    f.write_text(json.dumps([_multi(title="Ar Q?")]), "utf-8")
    calls = []
    row = {"id": "mkt-7", "title": "Ar Q?", "status": "open",
           "outcome_structure": "single_outcome"}
    monkeypatch.setattr(batch_create.app_api, "markets", lambda n: ([row], ""))
    monkeypatch.setattr(batch_create.app_api, "create_market",
                        lambda s: (_ for _ in ()).throw(AssertionError("no create")))
    monkeypatch.setattr(batch_create.app_api, "set_market_structure",
                        lambda mid, st: (calls.append((mid, st)), (True, st))[1])
    monkeypatch.setattr(batch_create, "validate", lambda s, now=None: [])
    reports, _ = batch_create.run(str(f), dry_run=False, alert=False)
    assert calls == [("mkt-7", "multi_winner")] and reports[0]["status"] == "created"
    row["outcome_structure"] = "multi_winner"
    calls.clear()
    reports, _ = batch_create.run(str(f), dry_run=False, alert=False)
    assert calls == [] and reports[0]["status"] == "skipped"


def test_two_named_outcomes_get_the_dual_line_chart():
    from arbus.app import wants_dual_chart

    assert wants_dual_chart([{"label": "LSDP"}, {"label": "„Nemuno aušra“"}])
    assert not wants_dual_chart([{"label": "Taip"}, {"label": "Ne"}])
    assert not wants_dual_chart([{"label": "A"}, {"label": "B"}, {"label": "C"}])


def test_vs_image_replaces_image_url_and_strips_helper_fields(monkeypatch):
    from arbus import batch_create, matchimage

    seen = {}

    def fake(urls, name, caption="", fetch_bytes=None, style="logos"):
        seen.update(urls=urls, name=name, caption=caption, style=style)
        return "https://x.supabase.co/storage/v1/object/public/market-images/auto/games/a.png"
    monkeypatch.setattr(matchimage, "game_image", fake)
    spec = {"title": "Naglis Kanišauskas vs Ignas Pauliukevičius", "image_url": "https://fallback/x.jpg",
            "image_vs": ["https://a.png", "https://b.png"], "image_style": "fighters",
            "image_caption": "UTMA 20"}
    out = batch_create.with_vs_image(spec)
    assert out["image_url"].endswith("/a.png")
    assert not any(k in out for k in ("image_vs", "image_style", "image_caption"))
    assert seen["style"] == "fighters" and seen["urls"] == ["https://a.png", "https://b.png"]
    # upload failure -> keep the fallback image
    monkeypatch.setattr(matchimage, "game_image", lambda *a, **k: None)
    assert batch_create.with_vs_image(spec)["image_url"] == "https://fallback/x.jpg"


def test_image_file_is_uploaded_as_is(monkeypatch, tmp_path):
    from arbus import batch_create, matchimage
    f = tmp_path / "poster.png"
    f.write_bytes(b"PNGDATA")
    seen = {}
    monkeypatch.setattr(matchimage, "upload", lambda data, name: seen.update(data=data, name=name) or "https://x/p.png")
    out = batch_create.with_vs_image({"title": "A vs B", "image_url": "https://old", "image_file": str(f)})
    assert out == {"title": "A vs B", "image_url": "https://x/p.png"} and seen["data"] == b"PNGDATA"


def test_rerun_replaces_picture_of_existing_market(monkeypatch, tmp_path):
    import json
    from arbus import app as app_api, batch_create, matchimage
    f = tmp_path / "p.png"
    f.write_bytes(b"X")
    spec = {"title": "A vs B", "subtitle": "s", "category": "sportas", "image_url": "https://old", "liquidity": 10,
            "rules": "r", "context": "c", "closes_at": "2030-01-01T00:00:00+00:00", "image_file": str(f),
            "options": [{"label": "A", "probability": 50}, {"label": "B", "probability": 50}]}
    batch = tmp_path / "b.json"
    batch.write_text(json.dumps([spec]))
    row = {"id": "m1", "title": "A vs B", "status": "open", "image_url": "https://old"}
    monkeypatch.setattr(app_api, "markets", lambda *a, **k: ([row], ""))
    monkeypatch.setattr(matchimage, "upload", lambda data, name: "https://new/" + name + ".png")
    calls = []
    monkeypatch.setattr(app_api, "update_market", lambda r, **k: calls.append(k) or (True, "ok"))
    reports, err = batch_create.run(str(batch), dry_run=False, alert=False)
    assert err == "" and reports[0]["status"] == "updated"
    assert calls == [{"image_url": "https://new/batch-a-vs-b-poster.png"}]


def test_update_only_never_creates_and_swaps_picture(monkeypatch, tmp_path):
    import json
    from arbus import app as app_api, batch_create
    batch = tmp_path / "b.json"
    batch.write_text(json.dumps([
        {"title": "Live one", "update_only": True, "image_url": "https://upload.wikimedia.org/x.jpg"},
        {"title": "Missing one", "update_only": True, "image_url": "https://upload.wikimedia.org/x.jpg"}]))
    row = {"id": "m1", "title": "Live one", "status": "closed", "image_url": "https://orai.kasvyksta.lt/a.jpg"}
    monkeypatch.setattr(app_api, "markets", lambda *a, **k: ([row], ""))
    monkeypatch.setattr(app_api, "create_market", lambda *a, **k: (_ for _ in ()).throw(AssertionError("created")))
    calls = []
    monkeypatch.setattr(app_api, "update_market", lambda r, **k: calls.append((r["id"], k)) or (True, "ok"))
    reports, err = batch_create.run(str(batch), dry_run=False, alert=False)
    assert err == ""
    assert [r["status"] for r in reports] == ["updated", "skipped"]
    assert calls == [("m1", {"image_url": "https://upload.wikimedia.org/x.jpg"})]


def test_update_only_validation():
    from arbus import batch_create
    assert batch_create.validate({"title": "A", "update_only": True, "image_url": "https://x/y.png"}) == []
    assert batch_create.validate({"title": "A", "update_only": True, "image_url": "http://x"}) != []
