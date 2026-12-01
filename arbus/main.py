"""CLI entry point.

    python -m arbus generate [--count 35] [--dry-run] [--skip-verify]
    python -m arbus promote <market_id> [<market_id> ...]
    python -m arbus list [--status candidate|needs_review|rejected|promoted]
    python -m arbus resolve [--apply]                     # Job 2: close markets
    python -m arbus check                                 # AI-check + Telegram alert
    python -m arbus settle                                # pay out after the undo window
    python -m arbus feedback "mažiau ekonomikos rinkų"   # teach future batches
    python -m arbus bot            # Telegram long-polling bot (/markets)
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date

from . import config, feedback, harvest, llm, notify, pipeline, pulse, report, store
from .schemas import FullSpec

log = logging.getLogger("arbus")


def cmd_generate(args: argparse.Namespace) -> int:
    if args.dry_run:
        items = harvest.harvest()
        print(harvest.headlines_block(items))
        signals = pulse.pulse()
        print("\n\n=== PULSE (live social/search signal) ===\n")
        print(pulse.pulse_block(signals))
        print(f"\n# {len(items)} headlines, {len(signals)} pulse signals", file=sys.stderr)
        return 0

    result = pipeline.run_batch(count=args.count, skip_verify=args.skip_verify)
    notify.notify_batch(result.batch_id, len(result.accepted),
                        result.needs_review, result.report_path)
    print(f"\nBatch {result.batch_id}: {len(result.accepted)} accepted "
          f"({result.needs_review} need review), {len(result.rejected)} rejected")
    print(f"Report: {result.report_path}\nExport: {result.export_path}")
    return 0


def cmd_promote(args: argparse.Namespace) -> int:
    today = date.today()
    conn = store.connect()
    system = llm.load_prompt("system")
    exit_code = 0

    for market_id in args.market_ids:
        row = store.get_market(conn, market_id)
        if row is None:
            log.error("market #%d not found", market_id)
            exit_code = 1
            continue
        candidate_json = json.dumps(
            {k: row[k] for k in row.keys() if k not in ("id",)}, ensure_ascii=False, indent=2
        )
        log.info("promoting market #%d: %s", market_id, row["question_lt"])
        prompt = llm.load_prompt("promote", today=today.isoformat(), candidate=candidate_json)
        research_text = llm.research(prompt, system=system, max_uses=10, max_tokens=16000)
        spec = llm.structure(
            "Convert this full-mode market specification into the structured format, "
            "copying Lithuanian text faithfully:\n\n" + research_text,
            FullSpec,
        )
        store.save_full_spec(conn, market_id, spec)
        conn.commit()
        path = report.append_full_spec(row["batch_id"], market_id, spec)
        print(f"#{market_id} promoted — spec appended to {path}")

    conn.close()
    return exit_code


def cmd_list(args: argparse.Namespace) -> int:
    conn = store.connect()
    rows = store.list_markets(conn, status=args.status)
    for r in rows:
        flag = {"needs_review": "⚠️", "rejected": "✗", "promoted": "★"}.get(r["status"], " ")
        print(f"{flag} #{r['id']:>4} [{r['status']:<12}] {r['resolve_by']} {r['question_lt']}")
    conn.close()
    return 0


def cmd_resolve(args: argparse.Namespace) -> int:
    from . import resolve

    today = date.today()
    conn = store.connect()
    rows = resolve.due_markets(conn, today, limit=args.limit)
    if not rows:
        print("No markets are due for resolution.")
        conn.close()
        return 0

    print(f"Checking {len(rows)} market(s) whose resolution date has passed...\n")
    verdicts = resolve.check_markets(rows, today)

    freezing = leaving = 0
    for i, row in enumerate(rows, 1):
        v = verdicts[i]
        options = json.loads(row["options_json"])
        freeze, detail = resolve.should_freeze(v, options)
        flag = "🧊" if freeze else "·"
        print(f"{flag} #{row['id']} {row['question_lt']}")
        print(f"    {v['verdict']}"
              + (f" → {detail}" if freeze else "")
              + f" | {v['confidence']} | {v['reason']}")
        if v["source"]:
            print(f"    source: {v['source']}")
        if not freeze:
            print(f"    left trading: {detail}")
        if args.apply:
            resolve.record(conn, row["id"], v, freeze=freeze, note=v["reason"])
        freezing += freeze
        leaving += not freeze
        print()

    if args.apply:
        conn.commit()
        print(f"Froze {freezing} market(s) for admin review; left {leaving} trading.")
        print("Nothing was settled — the admin decides in the dashboard, and "
              "settlement waits for the undo window.")
    else:
        print(f"Dry run — nothing written. Would freeze {freezing}, "
              f"leave {leaving} trading. Re-run with --apply.")
    conn.close()
    return 0


def cmd_settle(args: argparse.Namespace) -> int:
    """Pay out markets whose undo window has expired.

    Run this on a short schedule (every minute or two). Until it runs, an
    admin's decision is still reversible — which is the whole point of the
    delay, but it also means settlement never happens without this.
    """
    from . import resolution

    conn = store.connect()
    pending = resolution.due_for_settlement(conn)
    if not pending:
        waiting = conn.execute(
            "SELECT COUNT(*) FROM markets WHERE resolution_state = 'RESOLVING'"
        ).fetchone()[0]
        print(f"Nothing to settle. {waiting} market(s) still inside the "
              f"{config.SETTLEMENT_DELAY_MINUTES}-minute undo window.")
        conn.close()
        return 0

    if args.dry_run:
        for row in pending:
            print(f"would settle #{row['id']} — {row['admin_decision']} "
                  f"{row['resolution_option']}: {row['question_lt']}")
        conn.close()
        return 0

    for row in pending:
        summary = resolution.settle(conn, row["id"])
        paid = sum(amount for _, amount in summary["paid"])
        lost = sum(amount for _, amount in summary["forfeited"])
        print(f"#{row['id']} {summary['decision']} {summary['option']} — "
              f"paid {paid} Arbucks, forfeited {lost}")
    conn.commit()
    conn.close()
    return 0


def cmd_app(args: argparse.Namespace) -> int:
    """Show the markets the Arbus app itself is serving.

    This is the connection test: if it lists your app's markets, the generator
    can read the app, and every future batch will avoid duplicating them.
    """
    from . import publish

    if not config.ARBUS_API_URL:
        print("ARBUS_API_URL is not set in .env — nothing to connect to.")
        return 1

    rows, error = publish.fetch_app_markets(args.limit)
    if error:
        print(f"❌ Could not read the app: {error}")
        return 1

    print(f"✅ Connected. The app is serving {len(rows)} market(s).\n")
    for row in rows:
        question = publish.question_of(row) or "(no question field found)"
        created = str(row.get("created_at", ""))[:10]
        status = row.get("status") or row.get("state") or ""
        options = row.get("market_options") or row.get("options") or []
        print(f"· {created} {question}")
        if status:
            print(f"    status: {status}")
        if isinstance(options, list) and options:
            labels = [str(o.get("label") or o.get("name") or o.get("title") or o)
                      if isinstance(o, dict) else str(o) for o in options]
            print(f"    options: {' / '.join(labels[:6])}")

    if args.schema:
        from . import app as app_api

        print("\n── Columns each endpoint returns ──")
        if rows:
            print(f"markets: {', '.join(sorted(rows[0].keys()))}")
            statuses = sorted({app_api.status_of(r) for r in rows if app_api.status_of(r)})
            print(f"statuses in use: {', '.join(statuses) or '(none)'}")
            frozen = ", ".join(sorted(config.APP_FROZEN_STATUSES & set(statuses))) or "(none)"
            print(f"of those, treated as frozen: {frozen}")
        for label, fetch in (("option_price_history", app_api.price_history),
                             ("admin_recent_trades", app_api.recent_trades),
                             ("admin_list_profiles", app_api.profiles)):
            data, err = fetch()
            if err:
                print(f"{label}: ⚠️ {err}")
            elif data:
                print(f"{label}: {', '.join(sorted(data[0].keys()))}")
            else:
                print(f"{label}: (reachable, no rows yet)")
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    """Circuit breaker against live app data.

    The breaker logic existed but had nothing to look at — price history and
    trades live in the app. This reads both, finds markets where the price
    swung AND several distinct users pushed it, and tells the team. It changes
    nothing in the app: stopping a market is still a human's click.
    """
    from . import app as app_api, notify

    if not config.ARBUS_API_URL:
        print("ARBUS_API_URL is not set in .env — no live data to watch.")
        return 1

    # Remind the active thresholds every run, so the setting is never a guess.
    freeze_state = ("ĮJUNGTAS" if args.freeze else "išjungtas (tik įspėja)")
    print(f"⚙️  Circuit breaker: ≥{config.CB_PRICE_MOVE:.0%} kainos judesys IR "
          f"≥{config.CB_MIN_DISTINCT_USERS} vartotojai per {args.window} min. "
          f"| Auto-stabdymas: {freeze_state}")
    print(f"   📌 Pasiūlytoms rinkoms griežčiau: ≥{config.CB_PROPOSED_PRICE_MOVE:.0%} "
          f"IR ≥{config.CB_PROPOSED_MIN_DISTINCT_USERS} vartotojai per "
          f"{config.CB_PROPOSED_WINDOW_MINUTES} min.")
    print("   (keisk .env: CB_PRICE_MOVE / CB_MIN_DISTINCT_USERS / CB_WINDOW_MINUTES "
          "+ CB_PROPOSED_*; stabdymui reikia --freeze + ARBUS_WRITE_KEY)\n")

    if args.interval:
        import time
        from datetime import datetime, timezone

        print(f"Watching every {args.interval}s — Ctrl+C to stop.", flush=True)
        while True:
            stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
            print(f"\n⏱️  {stamp} UTC — tikrinu…", flush=True)
            _watch_once(args)
            sys.stdout.flush()          # stream each pass live (CI pipes buffer)
            time.sleep(args.interval)

    return _watch_once(args)


def _watch_once(args: argparse.Namespace) -> int:
    from datetime import datetime, timezone
    from . import app as app_api, notify

    now = datetime.now(timezone.utc)
    watermarks = _load_breaker_watermarks()
    rows, error = app_api.breaker_candidates(window_minutes=args.window, now=now,
                                             since=watermarks)
    if error:
        print(f"❌ {error}")
        return 1
    if not rows:
        print(f"No price movement in the last {args.window} min.")
        return 0

    tripped = [r for r in rows if r["tripped"]]
    for item in rows[:15]:
        flag = "🚨" if item["tripped"] else "·"
        tag = " 📌" if item.get("proposed") else ""
        question = app_api.question_of(item["market"]) or app_api.market_id_of(item["market"])
        moves = app_api.format_option_moves(item.get("options")) or f"{item['move']:+.0%}"
        win = item.get("window", args.window)
        print(f"{flag}{tag} {moves} | {item['users']} user(s) / {win}min — {question}")

    print(f"\n{len(tripped)} market(s) trip the breaker. Default: "
          f"≥{config.CB_PRICE_MOVE:.0%} move AND ≥{config.CB_MIN_DISTINCT_USERS} users "
          f"in {args.window} min; 📌 proposed: ≥{config.CB_PROPOSED_PRICE_MOVE:.0%} AND "
          f"≥{config.CB_PROPOSED_MIN_DISTINCT_USERS} users in "
          f"{config.CB_PROPOSED_WINDOW_MINUTES} min.")

    frozen_now: list[str] = []
    freeze_errors: list[str] = []
    if tripped and args.freeze:
        for item in tripped:
            mid = app_api.market_id_of(item["market"])
            ok, detail = app_api.freeze_market(mid)
            print(f"   {'🧊' if ok else '❌'} {mid}: {detail}")
            if ok:
                frozen_now.append(mid)
            else:
                freeze_errors.append(detail)

    if tripped and not args.no_telegram:
        lines = ["🚨 ĮTARTINAS SRAUTAS", ""]
        for item in tripped:
            moves = app_api.format_option_moves(item.get("options"))
            if not moves:
                moves = f"{item['move']:+.0%} judesys"
            lines.append(f"· {app_api.question_of(item['market'])}")
            lines.append(f"  {moves} | {item['users']} vartotojai")
        lines += ["", "Kainos šuolis + keli skirtingi vartotojai ta pačia kryptimi "
                      "dažniausiai reiškia, kad kažkas jau žino rezultatą."]
        # Say what the bot ACTUALLY did — froze, tried-and-failed, or only alerts.
        if frozen_now:
            lines.append(f"🧊 Botas SUSTABDĖ {len(frozen_now)} rinką (-as). "
                         "Paleisk `arbus check`.")
        elif args.freeze and freeze_errors:
            lines.append(f"⚠️ Botas BANDĖ sustabdyti, bet NEPAVYKO: "
                         f"{freeze_errors[0][:160]}. Sustabdyk rankiniu būdu.")
        else:
            lines.append("ℹ️ Auto-stabdymas išjungtas — sustabdyk dashboarde "
                         "ir paleisk `arbus check`.")
        notify.send("\n".join(lines))
        print("Telegram alert sent.")

    if tripped:
        # Remember this jump so a later run — after an admin reopens the market —
        # does not close it again on the same movement. Only a fresh jump, after
        # this watermark, will trip it next time.
        for item in tripped:
            watermarks[app_api.market_id_of(item["market"])] = now
        _save_breaker_watermarks(watermarks)
        print(f"Watermark saved for {len(tripped)} market(s) "
              f"→ {config.BREAKER_LEDGER_PATH}")
    return 0


def cmd_games(args: argparse.Namespace) -> int:
    """Create LKL / TOPLYGA game markets about a week ahead."""
    from . import games

    reports = games.run(dry_run=args.dry_run, alert=not args.no_telegram)
    for r in reports:
        extra = " / ".join(f"{o['label']} {o['probability']}%" for o in r.get("options", []))
        extra = f"{extra}  ({r['detail']})" if extra and r.get("detail") else extra or r.get("detail", "")
        print(f"{r['status']:13} {r['title']}  {extra}")
    if not reports:
        print("nėra naujų rungtynių per artimiausią savaitę")
    return 1 if any(r["status"] == "error" for r in reports) else 0


def cmd_weather(args: argparse.Namespace) -> int:
    """Resolve daily-max-temperature (orai) markets from the official Meteo LT API.

    Runs one pass (or loops with --interval): reads the running day's max per
    market, resolves the top bucket early once it is mathematically locked, and
    resolves the rest once the last hourly measurement of the LT day arrives.
    Resolving pays balances, so it needs the service_role key and is opt-in:
    without it (or with --no-resolve) the bot only monitors and alerts.
    """
    from . import weather

    if not config.ARBUS_API_URL:
        print("ARBUS_API_URL is not set in .env — no app markets to read.")
        return 1

    # --preview: just print the markets the bot would create (uses the free
    # forecast; no key, no writes). Shows every horizon day/city for judging.
    if getattr(args, "preview", False):
        from datetime import datetime, timezone
        rows, err = weather.app_api.markets(200)
        if err:
            print(f"❌ {err}")
            return 1
        tz = weather._tz()
        specs = weather.plan_new_markets(rows, datetime.now(timezone.utc), tz,
                                         skip_existing=False)
        print(f"🔮 Peržiūra — {len(specs)} rinka(-os):\n")
        for s in specs:
            lt = s.get("forecast_max")
            print(f"· {s['title']}  (centras ~{s['forecast_mu']:.1f}°C, σ {s['forecast_sigma']:.2f}, "
                  f"Meteo LT {'—' if lt is None else f'{lt:.1f}'}, "
                  f"modeliai {s.get('forecast_models') or '—'}, uždaroma {s['closes_at']})")
            for o in s["options"]:
                print(f"    {o['probability']:>3}%  {o['label']}")
            print()
        return 0

    do_resolve = not args.no_resolve
    do_create = not args.no_create
    alert = not args.no_telegram
    resolve_state = "ĮJUNGTAS" if do_resolve else "IŠJUNGTAS (tik stebi + įspėja)"
    rpc_sig = (f"{config.APP_RESOLVE_RPC}({config.APP_RESOLVE_RPC_MARKET_PARAM}, "
               f"{config.APP_RESOLVE_RPC_OPTION_PARAM})")
    print(f"🌡️  Weather bot: kategorija='{config.WEATHER_CATEGORY}', "
          f"tz={config.WEATHER_TZ}, šaltinis=api.meteo.lt")
    print(f"   Botas TIK resolvina (prekybos neuždaro). Resolve ne anksčiau "
          f"{config.WEATHER_RESOLVE_MIN_HOUR}:00; anksti kai TOP užrakinta arba "
          f"maks krenta {config.WEATHER_DECLINE_HOURS}+ val.; kitaip — dienos gale.")
    print(f"   Rezultato nustatymas: {resolve_state} | RPC={rpc_sig}")
    if do_resolve and not config.ARBUS_WRITE_KEY:
        print("   ⚠️  Nėra ARBUS_WRITE_KEY (service_role) — resolve neveiks, "
              "tik stebėjimas.")
    print()

    def once() -> int:
        reports, error = weather.run(alert=alert, do_resolve=do_resolve,
                                     do_create=do_create,
                                     force_create=getattr(args, "create_now", False))
        if error:
            print(f"❌ {error}")
            return 1
        if not reports:
            print("Nėra aktyvių orų rinkų.")
            return 0
        for r in reports:
            icon = {"resolved": "✅", "would-resolve": "📝", "watch": "·",
                    "wait": "⏳", "done": "🔒", "skip": "⤼", "error": "❌",
                    "created": "🆕", "would-create": "🆕"
                    }.get(r.get("status"), "·")
            if r.get("status") in ("created", "would-create", "error") and r.get("city"):
                opts = " · ".join(f"{o['probability']}% {o['label']}" for o in r.get("options", []))
                print(f"{icon} {r['status']} {r['city']} {r['date']} "
                      f"(~{r.get('forecast_mu', r.get('forecast_max')) or 0:.1f}°C) — {opts} "
                      f"{r.get('detail', '')}")
                continue
            mx = r.get("max")
            mxs = f" | max {mx:.1f}°C" if isinstance(mx, (int, float)) else ""
            extra = r.get("option") or r.get("note") or r.get("reason") or ""
            print(f"{icon} {r.get('status')}{mxs} "
                  f"{('— ' + str(extra)) if extra else ''} [{r.get('market_id')}]")
        print(f"\n{sum(1 for r in reports if r.get('status') == 'resolved')} išspręsta, "
              f"{sum(1 for r in reports if r.get('status') == 'created')} sukurta.")
        return 0

    if args.interval:
        import time
        from datetime import datetime, timezone
        print(f"Stebiu kas {args.interval}s — Ctrl+C sustabdyti.", flush=True)
        while True:
            stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
            print(f"\n⏱️  {stamp} UTC — tikrinu…", flush=True)
            once()
            sys.stdout.flush()
            time.sleep(args.interval)
    return once()


def cmd_series(args: argparse.Namespace) -> int:
    """Create the self-running weekly cinema/music markets, one after another.

    Each series keeps exactly one live market: the next week's is created only
    once the current one has resolved. Options + starting probabilities come
    from a metered LLM research call whose EUR cost is reported. Resolution is
    handled by `arbus weather` (the LKC/AGATA resolvers run there).
    """
    from datetime import datetime, timezone
    from . import series

    if not config.ARBUS_API_URL:
        print("ARBUS_API_URL is not set in .env — no app markets to read.")
        return 1

    enabled = [s["key"] for s in series.series_registry() if s["enabled"]]
    print(f"🎬🎵 Series bot: {', '.join(enabled) or '(nė vieno įjungto)'} | "
          f"likvidumas {config.SERIES_CINEMA_LIQUIDITY}/{config.SERIES_MUSIC_LIQUIDITY} | "
          f"uždaroma {config.SERIES_CLOSE_HOUR:02d}:{config.SERIES_CLOSE_MINUTE:02d}")

    # --preview: run the research and print what WOULD be created (still spends
    # the research call, so the real options/probabilities are shown), no writes.
    if args.preview:
        from . import series as series_mod
        rows, err = series_mod.app_api.markets(200)
        if err:
            print(f"❌ {err}")
            return 1
        tz = series_mod._tz()
        todo = series_mod.plan(rows, datetime.now(timezone.utc).astimezone(tz).date())
        if not todo:
            print("Nėra ką kurti — kiekviena serija jau turi aktyvią rinką "
                  "(arba laukia rezultato).")
            return 0
        reports = series_mod.create(todo, tz, alert=False, do_create=False)
        for r in reports:
            if r["status"] == "would-create":
                print(f"\n· [{r['series']}] {r['title']}  "
                      f"(💶 ~{r.get('cost_eur', 0):.2f} €)")
                for o in r["options"]:
                    print(f"    {o['probability']:>3}%  {o['label']}")
                if r.get("context"):
                    print(f"    ℹ️  {r['context']}")
            else:
                print(f"\n· [{r['series']}] ⚠️ {r.get('reason')}")
        return 0

    if not config.ARBUS_WRITE_KEY:
        print("   ⚠️  Nėra ARBUS_WRITE_KEY (service_role) — kūrimas neveiks.")

    reports, error = series.run(alert=not args.no_telegram,
                                do_create=not args.no_create)
    if error:
        print(f"❌ {error}")
        return 1
    if not reports:
        print("Nėra ką kurti — kiekviena serija jau turi aktyvią rinką.")
        return 0
    for r in reports:
        icon = {"created": "🆕", "would-create": "📝", "error": "❌"}.get(r["status"], "·")
        cost = r.get("cost_eur", 0.0)
        print(f"{icon} {r['status']} [{r['series']}] {r.get('title', '')} "
              f"💶 ~{cost:.2f} € {r.get('detail', '') or r.get('reason', '')}")
    print(f"\n{sum(1 for r in reports if r['status'] == 'created')} sukurta, "
          f"bendra kaina ~{sum(r.get('cost_eur', 0.0) for r in reports):.2f} €.")
    return 0


def cmd_resolve_batch(args: argparse.Namespace) -> int:
    """Resolve markets from a reviewed decision file (needs the service_role
    key). The whole file is refused if any entry does not match the app."""
    from . import manual_resolve

    reports, error = manual_resolve.run(args.file, dry_run=args.dry_run,
                                        alert=not args.no_telegram)
    if error:
        print(error)
        return 1
    for r in reports:
        icon = {"resolved": "✅", "would-resolve": "📝", "skip": "⏭️",
                "error": "❌"}.get(r["status"], "·")
        print(f"{icon} {r['detail']}")
    return 1 if any(r["status"] == "error" for r in reports) else 0


def cmd_audit(args: argparse.Namespace) -> int:
    """Daily free check + (with --llm) the weekly AI review of every market."""
    from . import audit

    text, findings = audit.run(use_llm=args.llm, alert=not args.no_telegram,
                               limit=args.limit)
    print(text)
    return 0


def cmd_date_freeze(args: argparse.Namespace) -> int:
    """Close date-ladder markets DATE_FREEZE_DAYS before their next date (Telegram)."""
    from . import app as app_api, datefreeze

    items = datefreeze.run(apply=not args.dry_run, alert=not args.no_telegram, days=args.days)
    for it in items:
        print(f"{'would close' if args.dry_run else 'closed'}: "
              f"{app_api.question_of(it['market'])} — {it['option'].get('label')}")
    if not items:
        print("nothing due")
    return 0


def cmd_create_batch(args: argparse.Namespace) -> int:
    """Create a reviewed batch of markets from a JSON file (needs the service_role
    key). Validates every spec first; skips titles that already exist."""
    from . import batch_create

    reports, error = batch_create.run(args.file, dry_run=args.dry_run,
                                      alert=not args.no_telegram)
    if error:
        print(f"❌ {error}")
        return 1
    for r in reports:
        icon = {"created": "🆕", "would-create": "📝", "skipped": "⏭️",
                "error": "❌"}.get(r["status"], "·")
        print(f"{icon} {r['status']:12} {r['title']}  {r.get('detail', '')}")
    errors = sum(1 for r in reports if r["status"] == "error")
    return 1 if errors else 0


def cmd_stats(args: argparse.Namespace) -> int:
    """Market health from the app's own trades. No LLM, no cost.

    Four questions, all answerable from data the app already exposes:
    which markets nobody bets on (and should therefore stop being generated),
    which ones are big enough to promote, which are trading past their own
    deadline (the expensive one under an AMM), and where our opening price was
    far from where the market actually settled.
    """
    from . import app as app_api, notify

    if not config.ARBUS_API_URL:
        print("ARBUS_API_URL is not set in .env — no app data to read.")
        return 1

    market_rows, error = app_api.markets(200)
    if error:
        print(f"❌ Could not read the app: {error}")
        return 1
    trades, trade_error = app_api.recent_trades()
    if trade_error:
        print(f"⚠️  Trades unavailable ({trade_error}) — dead/important skipped.")
    stats = app_api.trade_stats(trades, days=args.days)

    dead, important = [], []
    for row in market_rows:
        if not app_api.is_open(row):
            continue
        stat = app_api.market_stat(stats, row)
        # Lifetime volume lives on the market itself; recent bet count comes
        # from the trade window. Important = a lot of money AND many people.
        lifetime_volume = app_api.volume_of(row)
        if lifetime_volume >= config.IMPORTANT_VOLUME and stat["users"] >= config.IMPORTANT_USERS:
            important.append((row, {**stat, "volume": lifetime_volume}))
        elif trades and stat["trades"] < config.DEAD_MARKET_MIN_TRADES:
            dead.append((row, stat))

    overdue = app_api.overdue_markets(market_rows)

    print(f"🔥 SVARBIOS ({len(important)}) — ≥{config.IMPORTANT_VOLUME} Arbukų "
          f"ir ≥{config.IMPORTANT_USERS} vartotojų")
    for row, stat in important:
        print(f"  · {stat['volume']:.0f} Arbukų, {stat['users']} vartotojų — "
              f"{app_api.question_of(row)}")

    print(f"\n💀 NEGYVOS ({len(dead)}) — <{config.DEAD_MARKET_MIN_TRADES} statymų "
          f"per {args.days} d.")
    for row, stat in dead[:15]:
        print(f"  · {stat['trades']} statymai — {app_api.question_of(row)}")

    print(f"\n⏰ PRAVĖLUOTOS ({len(overdue)}) — terminas praėjo, o prekyba vyksta")
    for row in overdue:
        print(f"  · {app_api._pick(row, 'resolve_by', 'closes_at', default='?')} "
              f"{app_api.question_of(row)}")

    if not args.no_telegram and (important or overdue or dead):
        lines = ["📊 Arbus rinkų sveikata", ""]
        if overdue:
            lines.append(f"⏰ {len(overdue)} rinkos prekiauja po savo termino "
                         f"— tai tiesioginis AMM nuostolis:")
            lines += [f"  · {app_api.question_of(r)}" for r in overdue[:5]]
        if important:
            lines.append(f"\n🔥 {len(important)} rinkos verta iškelti į „breaking“:")
            lines += [f"  · {s['volume']:.0f} Arbukų, {s['users']} vartotojų — "
                      f"{app_api.question_of(r)}" for r, s in important[:5]]
        if dead:
            lines.append(f"\n💀 {len(dead)} rinkos be statymų per {args.days} d. "
                         f"— tokių nebegeneruoti.")
            lines += [f"  · {app_api.question_of(r)}" for r, _ in dead[:5]]
        notify.send("\n".join(lines))
        print("\nTelegram summary sent.")

    if dead and args.teach:
        note = ("Vengti temų, kurios negauna statymų: "
                + "; ".join(app_api.question_of(r) for r, _ in dead[:5]))
        feedback.append_feedback(note)
        print("Dead markets recorded in feedback.md for future batches.")
    return 0


def cmd_calibration(args: argparse.Namespace) -> int:
    """Where our opening probability sat versus the app's live price.

    This is the generator's own score. A market we opened at 20% that trades at
    80% was mispriced at birth, and the pattern across a batch says more about
    the prompt than any single review does.
    """
    from . import app as app_api

    if not config.ARBUS_API_URL:
        print("ARBUS_API_URL is not set in .env.")
        return 1

    market_rows, error = app_api.markets(200)
    if error:
        print(f"❌ {error}")
        return 1
    history, hist_error = app_api.price_history(500)
    if hist_error:
        print(f"❌ price history unavailable: {hist_error}")
        return 1
    prices = app_api.latest_prices(history)

    conn = store.connect()
    ours = {q.strip().lower(): p for q, p in conn.execute(
        "SELECT question_lt, probabilities_json FROM markets").fetchall()}
    conn.close()

    gaps = []
    for row in market_rows:
        question = app_api.question_of(row)
        stored = ours.get(question.strip().lower())
        if not stored:
            continue
        try:
            opening = json.loads(stored)[0]
        except (ValueError, IndexError):
            continue
        options = row.get("market_options") or row.get("options") or []
        live = next((prices[str(o.get("id"))] for o in options
                     if isinstance(o, dict) and str(o.get("id")) in prices), None)
        if live is None:
            continue
        gaps.append((abs(live - opening), opening, live, question))

    if not gaps:
        print("No overlap yet between our stored markets and live prices.")
        return 0

    gaps.sort(reverse=True)
    print(f"Comparing {len(gaps)} market(s); flagging gaps ≥ "
          f"{config.CALIBRATION_GAP:.0%}\n")
    for gap, opening, live, question in gaps[:args.limit]:
        flag = "⚠️" if gap >= config.CALIBRATION_GAP else " ·"
        print(f"{flag} mūsų {opening:.0%} → rinka {live:.0%}  ({gap:+.0%})  {question}")
    average = sum(g for g, _, _, _ in gaps) / len(gaps)
    print(f"\nAverage gap: {average:.1%} "
          f"({sum(1 for g, *_ in gaps if g >= config.CALIBRATION_GAP)} flagged)")
    return 0


def cmd_facts(args: argparse.Namespace) -> int:
    """Show what the deterministic data feeds return for a market question.

    This is the diagnostic for "the check said it couldn't find the Ignitis
    price / Vilnius temperature": those should come from a feed, not the model.
    A ✅ means the number is fetched and will be handed to the check; a ❌ with
    an error means the feed is unreachable from here (then it is a network/URL
    problem, not the model's fault).
    """
    from . import resolvers

    question = " ".join(args.question)
    rows = resolvers.diagnose(question)
    if not rows:
        print("Nė vienas duomenų feed'as netinka šiai rinkai — "
              "bus ieškoma per modelį (akcijos/oras/degalai netaikomi).")
        return 0
    for feed, fact, error in rows:
        if fact:
            print(f"✅ {feed}: {fact}")
        else:
            print(f"❌ {feed}: NEPAVYKO — {error}")
    ok = sum(1 for _, fact, _ in rows if fact)
    print(f"\n{ok}/{len(rows)} feed'ai atidavė duomenis. "
          + ("Šie faktai bus paduoti patikrai." if ok else
             "Nė vienas nepavyko — patikrink internetą/URL (žr. klaidą aukščiau)."))
    return 0


def cmd_feeds(_args: argparse.Namespace) -> int:
    """Show which news feeds are alive and how much each contributes."""
    rows = harvest.probe_feeds()
    for name, url, fresh, error in rows:
        flag = "✓" if fresh else "✗"
        print(f"{flag} {name:<16} {fresh:>4} straipsniai  {url}")
        if error:
            print(f"    {error[:120]}")
    dead = [n for n, _, f, _ in rows if not f]
    print(f"\n{len(rows) - len(dead)}/{len(rows)} feeds alive."
          + (f" Dead: {', '.join(dead)}" if dead else ""))
    return 0


def _load_ledger() -> set[str]:
    """Market ids already AI-checked (persisted across stateless CI runs)."""
    from pathlib import Path
    try:
        return set(json.loads(Path(config.CHECK_LEDGER_PATH).read_text("utf-8")))
    except (FileNotFoundError, ValueError):
        return set()


def _save_ledger(ids: set[str]) -> None:
    from pathlib import Path
    path = Path(config.CHECK_LEDGER_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(ids), indent=0), encoding="utf-8")


def _load_breaker_watermarks() -> dict:
    """{market id: aware datetime} the breaker last acted on a jump.

    Persisted (config.BREAKER_LEDGER_PATH) so a stateless CI run remembers what
    it already closed and does not re-close a reopened market on the same jump.
    """
    from pathlib import Path
    from datetime import datetime
    try:
        raw = json.loads(Path(config.BREAKER_LEDGER_PATH).read_text("utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    out = {}
    for mid, iso in raw.items():
        try:
            out[mid] = datetime.fromisoformat(iso)
        except (TypeError, ValueError):
            continue
    return out


def _save_breaker_watermarks(marks: dict) -> None:
    from pathlib import Path
    path = Path(config.BREAKER_LEDGER_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    serialisable = {mid: ts.isoformat() for mid, ts in marks.items()}
    path.write_text(json.dumps(serialisable, indent=0, sort_keys=True), encoding="utf-8")


def _proposal_group_key(item: dict) -> str:
    """Ledger identity of a market's proposal GROUP: the sorted set of its
    proposal ids. One proposal → one key; a dispute (a new proposal on the same
    market) changes the set → a fresh key → the market is re-checked with both."""
    ids = sorted(str(p.get("id")) for p in item.get("proposals", []))
    return "|".join(ids)


def cmd_check(args: argparse.Namespace) -> int:
    """Run the advisory AI check on frozen markets and alert Telegram.

    This is the step between "a user reported the outcome" and "the admin
    decides": it reads the cited source and sends the team a summary with the
    evidence. It decides nothing — the dashboard is where the decision happens.
    """
    from . import aicheck, llm, resolution

    # Show exactly which provider + model will run the check. This is the line
    # that catches the classic mix-up: setting OPENAI_AICHECK_MODEL but leaving
    # LLM_PROVIDER_AICHECK=perplexity means the check still runs on Perplexity.
    prov, model = llm.aicheck_target()
    print(f"🔎 Resolution check: provider={prov}, model={model} "
          f"(set by LLM_PROVIDER_AICHECK / {prov.upper()}_AICHECK_MODEL)\n")

    conn = store.connect()
    resolution.init(conn)          # picks up the ai_summary columns on old DBs
    alert = not args.no_telegram

    # --proposals: check ONLY markets a user proposed a resolution for (the cheap,
    # targeted trigger), letting the AI see the claimed outcome + cited source.
    # Each proposal is checked once — keyed by its id. Reopening a market without
    # a new proposal keeps the same id (no re-check); proposing again is a new row
    # with a new id, so THAT gets re-checked.
    if args.proposals:
        # Only a user's resolution proposal triggers the AI check. A market that
        # is merely closed or frozen without a proposal is NOT checked — the check
        # costs money and is wanted only when someone actually claimed an outcome.
        key_kind = "service_role (ARBUS_WRITE_KEY)" if config.ARBUS_WRITE_KEY else "anon"
        print(f"Skaitau market_resolution_proposals su {key_kind} raktu…")
        items, perr = aicheck.pending_app_proposals(args.limit)
        if perr:
            print(f"⚠️  Could not read proposals: {perr}")
        elif not items:
            print("ℹ️  Rasta 0 pasiūlymų. Jei vartotojai tikrai siūlė baigtis, "
                  "greičiausiai RLS slepia eilutes nuo šio rakto — įsitikink, kad "
                  "ARBUS_WRITE_KEY (service_role) yra secrets'uose, arba kad "
                  "lentelė ir stulpeliai vadinasi būtent taip.")
        ledger = _load_ledger()
        new = [it for it in items if _proposal_group_key(it) not in ledger]
        print(f"{len(new)} nauja(-os) rinka(-os) su pasiūlymais iš {len(items)} "
              "(kitos jau tikrintos).")
        import time
        for idx, it in enumerate(new):
            if idx and config.APP_CHECK_DELAY_SECONDS:
                time.sleep(config.APP_CHECK_DELAY_SECONDS)
            from . import app as app_api
            mkt = it["market"]
            print(f"\n— {len(it['proposals'])} pasiūlymas(-ai) rinkai "
                  f"{app_api.question_of(mkt) if mkt else it['proposals'][0].get('market_id')}")
            print(aicheck.review_app_proposal(it, alert=alert, deep=args.deep))
            ledger.add(_proposal_group_key(it))
        if new:
            _save_ledger(ledger)
        conn.close()
        return 0

    requests_ = ([conn.execute("SELECT * FROM resolution_requests WHERE id = ?",
                               (rid,)).fetchone() for rid in args.request_ids]
                 if args.request_ids else aicheck.pending_requests(conn, args.limit))
    requests_ = [r for r in requests_ if r is not None]

    freezes = [] if args.request_ids else aicheck.pending_freezes(conn, args.limit)

    # The app is the other half of the truth: an admin pausing a market in the
    # dashboard leaves no trace in this database, which is why "nothing frozen"
    # used to be printed while the app had stopped markets waiting.
    app_frozen: list[dict] = []
    if not args.request_ids and not args.no_app and config.ARBUS_API_URL:
        app_frozen, app_error = aicheck.pending_app_markets(conn, limit=args.limit)
        if app_error:
            print(f"⚠️  Could not read the app: {app_error}")
        if args.match:
            from . import app as app_api
            needle = args.match.lower()
            app_frozen = [m for m in app_frozen
                          if needle in app_api.question_of(m).lower()]
            print(f"(--match {args.match!r}: checking {len(app_frozen)} matching "
                  "market(s))")

    # --mark-seen: record the current closed/frozen markets as handled WITHOUT
    # checking them, to baseline before scheduling --only-new (so the existing
    # backlog is not re-checked on the first automated run).
    if args.mark_seen:
        from . import app as app_api
        seen = _load_ledger()
        seen.update(app_api.market_id_of(m) for m in app_frozen)
        _save_ledger(seen)
        print(f"Baseline: {len(app_frozen)} rinka(-os) pažymėta kaip matyta "
              f"(netikrinta). Ledger: {len(seen)} iš viso.")
        conn.close()
        return 0

    # --only-new: skip markets already in the ledger, so a scheduled run only
    # checks freshly proposed/closed markets. Stateless CI keeps the ledger in a
    # committed file (config.CHECK_LEDGER_PATH).
    ledger = _load_ledger() if args.only_new else set()
    if args.only_new:
        from . import app as app_api
        before = len(app_frozen)
        app_frozen = [m for m in app_frozen
                      if app_api.market_id_of(m) not in ledger]
        print(f"(--only-new: {len(app_frozen)} nauja(-os) iš {before} "
              "užšaldytų/uždarytų — kitos jau tikrintos)")

    if not requests_ and not freezes and not app_frozen:
        print("Nothing frozen is waiting for a check.")
        if not config.ARBUS_API_URL:
            print("(ARBUS_API_URL is not set, so markets frozen in the app are "
                  "invisible to this command — see README.)")
        conn.close()
        return 0

    for req in requests_:
        print(f"\n— request #{req['id']} on market #{req['market_id']} "
              f"({req['user_id']} → {req['proposed_option']})")
        summary = aicheck.review_request(conn, req["id"], alert=alert)
        conn.commit()
        print(summary)

    for market in freezes:
        print(f"\n— market #{market['id']} frozen: {market['freeze_reason']}")
        print(aicheck.review_freeze(conn, market["id"], alert=alert))

    from . import app as app_api
    import time
    for idx, market in enumerate(app_frozen):
        # Pace the checks: firing every market's web searches back-to-back
        # rate-limits the search tool (later markets come back "limit exceeded").
        if idx and config.APP_CHECK_DELAY_SECONDS:
            time.sleep(config.APP_CHECK_DELAY_SECONDS)
        print(f"\n— app market {app_api.market_id_of(market)} "
              f"[{app_api.status_of(market)}]: {app_api.question_of(market)}")
        print(aicheck.review_app_market(conn, market, alert=alert,
                                        deep=args.deep))
        conn.commit()
        ledger.add(app_api.market_id_of(market))

    if args.only_new and app_frozen:
        _save_ledger(ledger)               # remember what we just handled

    conn.commit()
    conn.close()
    print(f"\nChecked {len(requests_)} request(s), {len(freezes)} local freeze(s) "
          f"and {len(app_frozen)} app-frozen market(s)."
          + ("" if alert else " Telegram alerts skipped (--no-telegram)."))
    return 0


def cmd_rebuild_db(_args: argparse.Namespace) -> int:
    conn = store.connect()
    imported, skipped = store.rebuild_from_exports(conn)
    total = conn.execute("SELECT COUNT(*) FROM markets").fetchone()[0]
    conn.close()
    print(f"Imported {imported} markets from exports/ ({skipped} skipped as "
          f"already present or unreadable).")
    print(f"Database now holds {total} markets for duplicate checking.")
    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    from . import publish

    conn = store.connect()
    exit_code = 0
    for market_id in args.market_ids:
        row = store.get_market(conn, market_id)
        if row is None:
            log.error("market #%d not found", market_id)
            exit_code = 1
            continue
        if row["status"] == "rejected":
            log.error("#%d was rejected — refusing to publish", market_id)
            exit_code = 1
            continue
        if row["published_at"] and not args.force:
            print(f"#{market_id} already published at {row['published_at']} "
                  f"— use --force to send again")
            continue

        if args.dry_run:
            print(json.dumps(publish.market_payload(row), ensure_ascii=False, indent=2))
            continue

        ok, detail = publish.publish_market(row)
        if ok:
            publish.mark_published(conn, market_id, detail)
            conn.commit()
            print(f"#{market_id} published ({detail})")
        else:
            log.error("#%d publish failed: %s", market_id, detail)
            exit_code = 1

    conn.close()
    return exit_code


def cmd_feedback(args: argparse.Namespace) -> int:
    note = " ".join(args.text)
    line = feedback.append_feedback(note)
    if not line:
        print("Nothing to record (empty note).")
        return 1
    print(f"Saved to {feedback.FEEDBACK_PATH.name}: {line}")
    print("This guidance applies to every future batch.")
    return 0


def cmd_bot(args: argparse.Namespace) -> int:
    from . import bot

    return bot.poll_once() if args.once else bot.run()


def main() -> int:
    # Windows consoles default to cp1252, which cannot print Lithuanian text
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    parser = argparse.ArgumentParser(prog="arbus", description="Arbus market generator")
    sub = parser.add_subparsers(dest="command", required=True)

    g = sub.add_parser("generate", help="generate a new candidate batch")
    g.add_argument("--count", type=int, default=config.DEFAULT_BATCH_SIZE)
    g.add_argument("--dry-run", action="store_true", help="harvest headlines only, no LLM calls")
    g.add_argument("--skip-verify", action="store_true", help="skip the already-decided web check")
    g.set_defaults(func=cmd_generate)

    p = sub.add_parser("promote", help="write full-mode specs for selected markets")
    p.add_argument("market_ids", type=int, nargs="+")
    p.set_defaults(func=cmd_promote)

    ls = sub.add_parser("list", help="list stored markets")
    ls.add_argument("--status", choices=["candidate", "needs_review", "rejected", "promoted"])
    ls.set_defaults(func=cmd_list)

    rs = sub.add_parser("resolve",
                        help="sweep markets past their date and freeze the decided ones")
    rs.add_argument("--apply", action="store_true",
                    help="record findings and freeze (default is a dry run)")
    rs.add_argument("--limit", type=int, default=25)
    rs.set_defaults(func=cmd_resolve)

    st = sub.add_parser("settle",
                        help="pay out decisions whose undo window has expired")
    st.add_argument("--dry-run", action="store_true")
    st.set_defaults(func=cmd_settle)

    ap = sub.add_parser("app", help="list the markets the Arbus app is serving")
    ap.add_argument("--limit", type=int, default=50)
    ap.add_argument("--schema", action="store_true",
                    help="also print the column names the app returns")
    ap.set_defaults(func=cmd_app)

    fd = sub.add_parser("feeds", help="check which news feeds still work")
    fd.set_defaults(func=cmd_feeds)

    ft = sub.add_parser("facts",
                        help="show what the data feeds return for a market question")
    ft.add_argument("question", nargs="+",
                    help='e.g. arbus facts "Ar Ignitis akcija pakils virš 23 Eur?"')
    ft.set_defaults(func=cmd_facts)

    ck = sub.add_parser("check",
                        help="AI-check frozen markets and alert Telegram")
    ck.add_argument("request_ids", type=int, nargs="*",
                    help="specific resolution request ids (default: all pending)")
    ck.add_argument("--limit", type=int, default=10)
    ck.add_argument("--no-telegram", action="store_true",
                    help="print the summary without sending it to the team")
    ck.add_argument("--no-app", action="store_true",
                    help="skip markets frozen in the app, check local ones only")
    ck.add_argument("--match", metavar="TEXT",
                    help="only check app markets whose title contains TEXT "
                         '(case-insensitive), e.g. --match Eurovizij — much '
                         "faster than checking every frozen market")
    ck.add_argument("--deep", action="store_true",
                    help="pay for the web hunt on markets with no feed and no "
                         "source (~0.15-0.30 EUR each). Default off: such markets "
                         "are skipped with a manual-check note. Use it for the "
                         "few important markets, usually with --match")
    ck.add_argument("--proposals", action="store_true",
                    help="check ONLY markets a user proposed a resolution for "
                         "(market_resolution_proposals), letting the AI see the "
                         "claimed outcome + source. Each proposal checked once.")
    ck.add_argument("--only-new", action="store_true",
                    help="check only markets not already in the ledger — for a "
                         "scheduled run so newly proposed/closed markets are "
                         "checked once, not the whole backlog every time")
    ck.add_argument("--mark-seen", action="store_true",
                    help="record the current closed/frozen markets as handled "
                         "WITHOUT checking them (baseline before --only-new)")
    ck.set_defaults(func=cmd_check)

    wt = sub.add_parser("watch",
                        help="scan live prices and trades for circuit-breaker hits")
    wt.add_argument("--window", type=int, default=config.CB_WINDOW_MINUTES,
                    help="minutes of history to consider")
    wt.add_argument("--no-telegram", action="store_true")
    wt.add_argument("--freeze", action="store_true",
                    help="also stop trading in the app (needs a service_role key)")
    wt.add_argument("--interval", type=int, default=0,
                    help="keep running, scanning every N seconds (0 = once)")
    wt.set_defaults(func=cmd_watch)

    gm = sub.add_parser("games", help="create LKL/TOPLYGA game markets ~a week ahead")
    gm.add_argument("--dry-run", action="store_true", help="list, do not create")
    gm.add_argument("--no-telegram", action="store_true")
    gm.set_defaults(func=cmd_games)

    wx = sub.add_parser("weather",
                        help="create + resolve daily-max-temperature (orai) markets from Meteo LT")
    wx.add_argument("--no-telegram", action="store_true")
    wx.add_argument("--no-resolve", action="store_true",
                    help="monitor + alert only; do not call the resolve RPC "
                         "(same as leaving WEATHER_RESOLVE unset)")
    wx.add_argument("--no-create", action="store_true",
                    help="do not create the tomorrow/day-after markets")
    wx.add_argument("--create-now", action="store_true",
                    help="create missing horizon markets regardless of the hour gate")
    wx.add_argument("--preview", action="store_true",
                    help="print the markets that would be created (forecast-based, "
                         "no key, no writes) and exit")
    wx.add_argument("--interval", type=int, default=0,
                    help="keep running, checking every N seconds (0 = once)")
    wx.set_defaults(func=cmd_weather)

    se = sub.add_parser("series",
                        help="create self-running weekly cinema/music markets (one after another)")
    se.add_argument("--no-telegram", action="store_true")
    se.add_argument("--no-create", action="store_true",
                    help="research + report what would be created, but do not write")
    se.add_argument("--preview", action="store_true",
                    help="research and print the draft market(s) without creating them "
                         "(still spends the research call)")
    se.set_defaults(func=cmd_series)

    cb = sub.add_parser("create-batch",
                        help="create a reviewed batch of markets from a JSON file")
    cb.add_argument("file", help="e.g. markets/2026-10.json")
    cb.add_argument("--dry-run", action="store_true",
                    help="validate + show what would be created, write nothing")
    cb.add_argument("--no-telegram", action="store_true")
    cb.set_defaults(func=cmd_create_batch)

    rbt = sub.add_parser("resolve-batch",
                         help="resolve markets from a reviewed decision file")
    rbt.add_argument("file", help="e.g. markets/resolutions/2026-11-01.json")
    rbt.add_argument("--dry-run", action="store_true",
                     help="validate + show what would be resolved, write nothing")
    rbt.add_argument("--no-telegram", action="store_true")
    rbt.set_defaults(func=cmd_resolve_batch)

    au = sub.add_parser("audit", help="what needs resolving + stale prices (Telegram report)")
    au.add_argument("--llm", action="store_true",
                    help="also run the AI review of every long-running market (costs ~€)")
    au.add_argument("--limit", type=int, default=None, help="AI-review only the first N markets")
    au.add_argument("--no-telegram", action="store_true")
    au.set_defaults(func=cmd_audit)

    dfz = sub.add_parser("date-freeze", help="close date-ladder markets N days before each date")
    dfz.add_argument("--days", type=int, default=None)
    dfz.add_argument("--dry-run", action="store_true")
    dfz.add_argument("--no-telegram", action="store_true")
    dfz.set_defaults(func=cmd_date_freeze)

    stt = sub.add_parser("stats", help="market health: dead, important, overdue")
    stt.add_argument("--days", type=int, default=config.DEAD_MARKET_DAYS)
    stt.add_argument("--no-telegram", action="store_true")
    stt.add_argument("--teach", action="store_true",
                     help="write the dead markets into feedback.md")
    stt.set_defaults(func=cmd_stats)

    cal = sub.add_parser("calibration",
                         help="our opening probability vs the app's live price")
    cal.add_argument("--limit", type=int, default=20)
    cal.set_defaults(func=cmd_calibration)

    rb = sub.add_parser("rebuild-db",
                        help="rebuild the duplicate-check history from exports/")
    rb.set_defaults(func=cmd_rebuild_db)

    pub = sub.add_parser("publish", help="push selected markets to the Arbus app API")
    pub.add_argument("market_ids", type=int, nargs="+")
    pub.add_argument("--dry-run", action="store_true",
                     help="print the payload instead of sending it")
    pub.add_argument("--force", action="store_true",
                     help="publish again even if already published")
    pub.set_defaults(func=cmd_publish)

    fb = sub.add_parser("feedback", help="record a note that guides every future batch")
    fb.add_argument("text", nargs="+", help='e.g. arbus feedback "mažiau ekonomikos rinkų"')
    fb.set_defaults(func=cmd_feedback)

    b = sub.add_parser("bot", help="run the Telegram bot (long polling, or --once for cron)")
    b.add_argument("--once", action="store_true",
                   help="drain pending Telegram messages once and exit (for a "
                        "scheduled run with no always-on process); state is kept "
                        "in a committed file")
    b.set_defaults(func=cmd_bot)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
