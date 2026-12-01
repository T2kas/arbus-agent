"""Close date-ladder markets a few days before each date, for a human review.

A cumulative-date / survival market ("... iki ...?") has one option per date and
no per-option close, so it stays tradable right up to — and past — each date.
Near a date the answer is often practically known (nothing happened, two days
left) while the price is still stale; players bought "Ne" at 50 % one day before
(Dirksčio „3 sezonas“, 2026-11-28..30) and those bets had to be voided.

So DATE_FREEZE_DAYS (default 5) before the earliest unresolved date of an open
market, this closes the market and tells Telegram. The owner looks at it,
resolves the date if it is decided, and reopens the market. Each (market, date)
is closed only once: a ledger (state/date_freeze.json) remembers it, so a market
the owner reopened is not closed again for the same date — only for the next one.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone

from . import app as app_api, audit, config, notify

log = logging.getLogger(__name__)


def _load(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, ValueError):
        return {}


def _save(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1, sort_keys=True)
        fh.write("\n")


def next_date(m: dict) -> tuple[dict, datetime] | None:
    """The market's earliest unresolved dated option and its deadline."""
    best = None
    for o in audit._opts(m):
        if o.get("resolved_outcome"):
            continue
        d = audit.option_deadline(o.get("label") or "")
        if d and (best is None or d < best[1]):
            best = (o, d)
    return best


def due(rows: list[dict], now: datetime, done: dict, days: int) -> list[dict]:
    """Open dated markets whose next date is within `days` and not yet handled."""
    out = []
    for m in rows:
        if app_api.status_of(m) != "open":
            continue
        if (m.get("outcome_structure") or "") not in ("cumulative_date", "survival"):
            continue
        nd = next_date(m)
        if not nd:
            continue
        opt, deadline = nd
        key = f"{app_api.market_id_of(m)}|{opt.get('label')}"
        if key in done:
            continue
        # from 00:00 of the day `days` before the date (Nov 30 -> from Nov 25)
        if now >= deadline.replace(hour=0, minute=0) - timedelta(days=days):
            out.append({"market": m, "option": opt, "deadline": deadline, "key": key})
    return out


def run(*, apply: bool = True, alert: bool = True, now: datetime | None = None,
        days: int | None = None, ledger_path: str | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    days = config.DATE_FREEZE_DAYS if days is None else days
    path = ledger_path or config.DATE_FREEZE_LEDGER_PATH
    done = _load(path)
    rows, err = app_api.markets(1000, unresolved=True)
    if err:
        log.error("app: %s", err)
        return []
    items = due(rows, now, done, days)
    lines, failed = [], []
    for it in items:
        m = it["market"]
        title = app_api.question_of(m)
        label = it["option"].get("label")
        if apply:
            ok, detail = app_api.freeze_market(app_api.market_id_of(m))
            if not ok:
                failed.append(f"• {title} ({label}): {detail}")
                continue
            done[it["key"]] = now.isoformat(timespec="seconds")
        left = (it["deadline"] - now).days
        lines.append(f"• {title}\n  data: {label} (liko {max(left, 0)} d.)")
        log.info("date-freeze %s: %s %s", "closed" if apply else "would close", title, label)
    if apply and items:
        _save(path, done)
    if alert and (lines or failed):
        text = (f"🔒 Rinka uždaryta {days} d. prieš datą — peržiūrėk, išspręsk datą, jei jau aišku, "
                f"ir atidaryk rinką:\n\n" + "\n".join(lines))
        if failed:
            text += "\n\n⚠️ Nepavyko uždaryti:\n" + "\n".join(failed)
        notify.send(text)
    return items
