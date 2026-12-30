"""Resolve markets from a reviewed decision file (markets/resolutions/*.json).

For outcomes no feed can settle (a poll, a law, a release, a fight) the
decision is researched, written to a JSON file and reviewed in the repo; a push
then runs the resolve-markets workflow, which has the service_role key. Every
entry is checked against the app first and the whole file is refused if any
entry is wrong, so a typo can never pay the wrong side:

  * the market id must exist and its title must match exactly;
  * every named option label must exist in that market;
  * an already-resolved market or option is skipped (re-running is a no-op).

Entry forms (one per market):

  {"market_id": "...", "title": "...", "resolve": "<winning label>",
   "source": "https://...", "note": "why"}
  {"market_id": "...", "title": "...", "options": {"<date label>": "yes"|"no"},
   "source": "...", "note": "..."}               # date ladders ("... iki...?")
  {"market_id": "...", "title": "...", "split": ["<label>", "<label>"],
   "source": "...", "note": "..."}               # rules' equal-split clause
  {"market_id": "...", "title": "...", "freeze": true, "note": "..."}
                                                 # stop trading; an admin decides
  {"market_id": "...", "title": "...", "reprice": {"<label>": 63, ...},
   "note": "..."}                                # stale odds: new prices, every open
                                                 # option listed, summing to 100
  {"market_id": "...", "title": "...", "closes_at": "2027-12-31T23:59:00+02:00",
   "note": "..."}                                # move an open market's close time
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from . import app as app_api, notify


def load(path: str) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("resolution file must hold a JSON list")
    return data


def _option_by_label(market: dict, label: str) -> dict | None:
    for o in market.get("market_options") or []:
        if str(o.get("label") or "").strip() == label.strip():
            return o
    return None


def _open_options(market: dict) -> list[dict]:
    return [o for o in market.get("market_options") or [] if not o.get("resolved_outcome")]


def _reprice_problem(market: dict, prices: dict) -> str:
    """Why these prices cannot be applied, or "" when they can. The RPC only
    accepts single_outcome markets with every open option priced."""
    if market.get("outcome_structure") != "single_outcome":
        return "only single_outcome markets can be repriced"
    labels = [str(o.get("label") or "").strip() for o in _open_options(market)]
    if len(set(labels)) != len(labels) or set(labels) != {k.strip() for k in prices}:
        return f"reprice must list every open option once: {labels}"
    if any(not 0.5 <= p <= 99.5 for p in prices.values()):
        return "reprice values must be within 0.5-99.5"
    if abs(sum(prices.values()) - 100) > 0.001:
        return f"reprice values sum to {sum(prices.values())}, not 100"
    return ""


def _closes_at_problem(value) -> str:
    try:
        when = datetime.fromisoformat(str(value))
    except ValueError:
        return f"closes_at {value!r} is not ISO 8601"
    if when.tzinfo is None:
        return "closes_at has no timezone"
    if when <= datetime.now(timezone.utc):
        return f"closes_at {value} is not in the future"
    return ""


def plan(entries: list[dict], rows: list[dict]) -> tuple[list[dict], list[str]]:
    """Validate every entry against the live app rows. Returns (actions, errors);
    an action is {kind, market, entry, option(s)}. Any error → do nothing."""
    by_id = {app_api.market_id_of(r): r for r in rows}
    actions, errors = [], []
    for i, e in enumerate(entries, 1):
        mid, title = e.get("market_id", ""), e.get("title", "")
        m = by_id.get(mid)
        if not m:
            errors.append(f"#{i}: market {mid} not found in the app")
            continue
        if app_api.question_of(m).strip() != title.strip():
            errors.append(f"#{i}: title mismatch for {mid}: app has {app_api.question_of(m)!r}")
            continue
        kinds = [k for k in ("resolve", "options", "split", "freeze", "reprice", "closes_at") if k in e]
        if len(kinds) != 1:
            errors.append(f"#{i}: give exactly one of resolve / options / split / freeze / reprice / closes_at")
            continue
        kind = kinds[0]
        if kind == "freeze":
            # stop trading now (the outcome needs an admin-only step, e.g. a
            # ladder "Taip" that admin_resolve_option refuses from the bot)
            if app_api.status_of(m) != "open":
                actions.append({"kind": "skip", "market": m, "entry": e, "why": f"jau {app_api.status_of(m)}"})
            else:
                actions.append({"kind": "freeze", "market": m, "entry": e})
            continue
        if kind == "closes_at":
            problem = _closes_at_problem(e["closes_at"])
            if app_api.status_of(m) != "open":
                actions.append({"kind": "skip", "market": m, "entry": e, "why": f"jau {app_api.status_of(m)}"})
            elif problem:
                errors.append(f"#{i}: {problem} ({title!r})")
            else:
                actions.append({"kind": "closes_at", "market": m, "entry": e})
            continue
        if kind == "reprice":
            problem = _reprice_problem(m, e["reprice"])
            if app_api.status_of(m) != "open":
                actions.append({"kind": "skip", "market": m, "entry": e, "why": f"jau {app_api.status_of(m)}"})
            elif problem:
                errors.append(f"#{i}: {problem} ({title!r})")
            else:
                actions.append({"kind": "reprice", "market": m, "entry": e})
            continue
        if kind == "resolve":
            o = _option_by_label(m, e["resolve"])
            if not o:
                errors.append(f"#{i}: option {e['resolve']!r} not in {title!r}")
                continue
            if app_api.status_of(m) == "resolved":
                actions.append({"kind": "skip", "market": m, "entry": e, "why": "jau išspręsta"})
                continue
            actions.append({"kind": "resolve", "market": m, "entry": e, "option": o})
        elif kind == "split":
            opts = [_option_by_label(m, lbl) for lbl in e["split"]]
            if not all(opts) or len(opts) < 2:
                errors.append(f"#{i}: split labels {e['split']} not all in {title!r}")
                continue
            if app_api.status_of(m) == "resolved":
                actions.append({"kind": "skip", "market": m, "entry": e, "why": "jau išspręsta"})
                continue
            actions.append({"kind": "split", "market": m, "entry": e, "options": opts})
        else:
            for label, outcome in e["options"].items():
                o = _option_by_label(m, label)
                if not o:
                    errors.append(f"#{i}: option {label!r} not in {title!r}")
                    continue
                if outcome not in ("yes", "no"):
                    errors.append(f"#{i}: outcome for {label!r} must be yes/no")
                    continue
                if o.get("resolved_outcome"):
                    actions.append({"kind": "skip", "market": m, "entry": e,
                                    "why": f"{label} jau {o['resolved_outcome']}"})
                    continue
                actions.append({"kind": "option", "market": m, "entry": e, "option": o,
                                "outcome": outcome})
    return actions, errors


def _describe(a: dict) -> str:
    title = app_api.question_of(a["market"])
    if a["kind"] == "resolve":
        return f"{title} → {a['option']['label']}"
    if a["kind"] == "split":
        return f"{title} → po lygiai: {', '.join(o['label'] for o in a['options'])}"
    if a["kind"] == "option":
        word = "Taip" if a["outcome"] == "yes" else "Ne"
        return f"{title} · {a['option']['label']} → {word}"
    if a["kind"] == "freeze":
        return f"{title} → sustabdyta prekyba (laukia admino sprendimo)"
    if a["kind"] == "closes_at":
        return (f"{title} → uždaroma {a['entry']['closes_at'][:16].replace('T', ' ')} "
                f"(buvo {str(a['market'].get('closes_at') or '—')[:16].replace('T', ' ')})")
    if a["kind"] == "reprice":
        old = {o["label"].strip(): float(o.get("probability") or 0) for o in _open_options(a["market"])}
        return f"{title} → nauji %: " + ", ".join(
            f"{k} {old[k.strip()]:.0f}→{v:g}" for k, v in a["entry"]["reprice"].items())
    return f"{title} (praleista: {a['why']})"


def execute(a: dict) -> tuple[bool, str]:
    mid = app_api.market_id_of(a["market"])
    if a["kind"] == "resolve":
        return app_api.resolve_market(mid, a["option"]["id"])
    if a["kind"] == "split":
        return app_api.resolve_split(mid, [o["id"] for o in a["options"]])
    if a["kind"] == "option":
        return app_api.settle_option(mid, a["option"]["id"], a["outcome"])
    if a["kind"] == "freeze":
        return app_api.freeze_market(mid)
    if a["kind"] == "closes_at":
        return app_api.update_market(a["market"], closes_at=a["entry"]["closes_at"])
    if a["kind"] == "reprice":
        prices = {k.strip(): v for k, v in a["entry"]["reprice"].items()}
        return app_api.reprice_market(mid, {o["id"]: prices[o["label"].strip()]
                                            for o in _open_options(a["market"])})
    return True, "skip"


def run(path: str, *, dry_run: bool, alert: bool = True) -> tuple[list[dict], str]:
    entries = load(path)
    rows, err = app_api.markets(1000)
    if err:
        return [], f"app: {err}"
    actions, errors = plan(entries, rows)
    if errors:
        msg = "❌ Resolve failas atmestas, niekas nekeista:\n" + "\n".join(errors)
        if alert and not dry_run:
            notify.send(msg)
        return [], msg
    reports = []
    for a in actions:
        line = _describe(a)
        if a["kind"] == "skip" or dry_run:
            reports.append({"status": "skip" if a["kind"] == "skip" else "would-resolve",
                            "detail": line})
            continue
        ok, detail = execute(a)
        reports.append({"status": "resolved" if ok else "error",
                        "detail": line if ok else f"{line}: {detail}"})
    if alert and not dry_run and any(r["status"] != "skip" for r in reports):
        done = [r for r in reports if r["status"] == "resolved"]
        bad = [r for r in reports if r["status"] == "error"]
        lines = [f"🧾 Rinkų sprendimai ({Path(path).name}): išspręsta {len(done)}"
                 + (f", klaidų {len(bad)}" if bad else "")]
        lines += [f"✅ {r['detail']}" for r in done] + [f"❌ {r['detail']}" for r in bad]
        notify.send("\n".join(lines))
    return reports, ""
