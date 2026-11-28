"""Create a prepared batch of markets from a JSON file (e.g. markets/2026-10.json).

Used for hand-curated batches (the monthly markets) that need the service_role
key, which lives only in GitHub Actions: the batch is reviewed in the repo, then
a workflow_dispatch run creates it. Every spec is validated first and nothing is
created if any spec is invalid; a market whose exact title already exists in the
app (and is not resolved) is skipped, so re-running the workflow cannot create
duplicates.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from . import app as app_api, notify

REQUIRED = ("title", "category", "image_url", "liquidity", "rules", "context",
            "options", "closes_at")


def load(path: str) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("batch file must hold a JSON list of market specs")
    return data


def validate(spec: dict, now: datetime | None = None) -> list[str]:
    """Problems with one spec ([] = valid)."""
    now = now or datetime.now(timezone.utc)
    if spec.get("update_only"):
        # {"title", "update_only": true, "image_url" or "image_file"}: swaps the picture of an
        # existing market, never creates one, so nothing else is needed or checked.
        errs = [] if spec.get("title") else ["missing title"]
        if not spec.get("image_file") and not str(spec.get("image_url") or "").startswith("https://"):
            errs.append("update_only needs image_file or an https image_url")
        return errs
    errs = [f"missing {k}" for k in REQUIRED if spec.get(k) in (None, "", [])]
    if errs:
        return errs
    opts = spec["options"]
    if len(opts) < 2:
        errs.append("needs at least 2 options")
    labels = [str(o.get("label") or "").strip() for o in opts]
    if any(not label for label in labels):
        errs.append("an option has no label")
    if len(set(labels)) != len(labels):
        errs.append("duplicate option labels")
    structure = spec.get("outcome_structure") or "single_outcome"
    if structure not in app_api.OUTCOME_STRUCTURES:
        errs.append(f"outcome_structure must be one of {', '.join(app_api.OUTCOME_STRUCTURES)}")
    elif structure != "single_outcome" and len(opts) < 3:
        errs.append(f"{structure} needs at least 3 options")
    probs = [o.get("probability") for o in opts]
    if any(not isinstance(p, (int, float)) or not 0 < p < 100 for p in probs):
        errs.append("every probability must be strictly between 0 and 100")
    elif structure == "single_outcome" and abs(sum(probs) - 100) > 0.01:
        # Only one-winner markets must sum to 100; multi_winner / date ladders
        # price each option on its own.
        errs.append(f"probabilities sum to {sum(probs)}, not 100")
    elif structure == "cumulative_date" and probs != sorted(probs):
        errs.append("cumulative_date probabilities must not decrease (later date >= earlier)")
    elif structure == "survival" and probs != sorted(probs, reverse=True):
        errs.append("survival probabilities must not increase (later date <= earlier)")
    try:
        closes = datetime.fromisoformat(str(spec["closes_at"]))
        if closes.tzinfo is None:
            errs.append("closes_at has no timezone")
        elif closes <= now:
            errs.append(f"closes_at {spec['closes_at']} is not in the future")
    except ValueError:
        errs.append(f"closes_at {spec['closes_at']!r} is not ISO 8601")
    if not str(spec["image_url"]).startswith("https://"):
        errs.append("image_url must be an https URL")
    if not isinstance(spec["liquidity"], int) or spec["liquidity"] <= 0:
        errs.append("liquidity must be a positive integer")
    return errs


def with_vs_image(spec: dict) -> dict:
    """A spec may carry "image_vs": [url_a, url_b] (+ optional "image_caption",
    "image_style": "logos"|"fighters"). The "A VS B" picture is built and
    uploaded here — the write key lives only in CI — and replaces image_url;
    on any failure the spec's own image_url stays."""
    pair = spec.get("image_vs")
    local = spec.get("image_file")
    if not pair and not local:
        return spec
    import re as _re

    from . import matchimage

    name = "batch-" + _re.sub(r"[^a-z0-9]+", "-", spec["title"].lower()).strip("-")[:80]
    if local:
        # "image_file": a PNG kept in the repo (e.g. an official fight poster), uploaded as is.
        try:
            url = matchimage.upload(Path(local).read_bytes(), name + "-poster")
        except OSError:
            url = None
    else:
        url = matchimage.game_image(list(pair), name, spec.get("image_caption", ""),
                                    style=spec.get("image_style", "logos"))
    out = {k: v for k, v in spec.items() if not k.startswith("image_") or k == "image_url"}
    if url:
        out["image_url"] = url
    return out


def existing_titles(rows: list[dict]) -> set[str]:
    """Titles of app markets that are not resolved — a new one with the same
    title would be a duplicate."""
    return {app_api.question_of(r).strip() for r in rows
            if app_api.status_of(r) != "resolved"}


def _open_row(rows: list[dict], title: str) -> dict | None:
    """The newest not-resolved app market with this exact title (markets() is
    newest-first)."""
    for r in rows:
        if app_api.question_of(r).strip() == title and app_api.status_of(r) != "resolved":
            return r
    return None


def run(path: str, *, dry_run: bool, alert: bool = True) -> tuple[list[dict], str]:
    specs = load(path)
    problems = {s.get("title", f"#{i}"): validate(s) for i, s in enumerate(specs)}
    bad = {t: e for t, e in problems.items() if e}
    if bad:
        lines = [f"{t}: {'; '.join(e)}" for t, e in bad.items()]
        return [], "batch invalid — nothing created:\n" + "\n".join(lines)
    rows, err = app_api.markets(500)
    if err:
        return [], f"cannot read the app: {err}"
    have = existing_titles(rows)
    reports = []
    for s in specs:
        title = s["title"].strip()
        if s.get("update_only"):
            row = _open_row(rows, title)
            if row is None:
                reports.append({"status": "skipped", "title": title, "detail": "no open market with this title"})
                continue
            url = with_vs_image(s).get("image_url") if s.get("image_file") else s.get("image_url")
            if not url:
                reports.append({"status": "error", "title": title, "detail": "picture upload failed"})
                continue
            if url == row.get("image_url"):
                reports.append({"status": "skipped", "title": title, "detail": "picture already set"})
                continue
            if dry_run:
                reports.append({"status": "would-update", "title": title, "detail": url})
                continue
            ok3, d3 = app_api.update_market(row, image_url=url)
            reports.append({"status": "updated" if ok3 else "error", "title": title,
                            "detail": "picture replaced" if ok3 else f"picture: {d3}"})
            continue
        structure = s.get("outcome_structure") or "single_outcome"
        if title in have:
            row = _open_row(rows, title)
            if (not dry_run and row is not None and structure != "single_outcome"
                    and (row.get("outcome_structure") or "single_outcome") != structure):
                # an earlier run created it but could not switch the structure
                ok2, d2 = app_api.set_market_structure(str(row.get("id")), structure)
                reports.append({"status": "created" if ok2 else "error", "title": title,
                                "detail": f"structure set to {structure}" if ok2
                                else f"setting structure {structure} FAILED: {d2}"})
                continue
            if not dry_run and row is not None and s.get("image_file"):
                # A poster added after the market was made: upload it and swap the picture.
                url = with_vs_image(s).get("image_url")
                if url and url != s.get("image_url") and url != row.get("image_url"):
                    ok3, d3 = app_api.update_market(row, image_url=url)
                    reports.append({"status": "updated" if ok3 else "error", "title": title,
                                    "detail": "picture replaced" if ok3 else f"picture: {d3}"})
                    continue
            reports.append({"status": "skipped", "title": title, "detail": "already exists"})
            continue
        if dry_run:
            reports.append({"status": "would-create", "title": title,
                            "detail": " / ".join(f"{o['label']} {o['probability']}%"
                                                 for o in s["options"])})
            continue
        s = with_vs_image(s)
        ok, detail = app_api.create_market(s)
        if ok and structure != "single_outcome":
            # The create RPC always makes a one-winner market; switch it now.
            if detail in ("", "ok"):
                # the RPC returned no id: find the market we just made by title
                fresh, _ = app_api.markets(50)
                row = _open_row(fresh or [], title)
                detail = str(row.get("id")) if row is not None else detail
            if detail in ("", "ok"):
                ok, detail = False, (f"created, but no market id returned — set "
                                     f"structure {structure} by hand")
            else:
                ok2, d2 = app_api.set_market_structure(detail, structure)
                if not ok2:
                    ok, detail = False, (f"created ({detail}) but setting structure "
                                         f"{structure} FAILED: {d2} — fix by hand")
        reports.append({"status": "created" if ok else "error", "title": title,
                        "detail": detail})
        have.add(title)
    if alert and not dry_run:
        created = [r for r in reports if r["status"] == "created"]
        errors = [r for r in reports if r["status"] == "error"]
        skipped = [r for r in reports if r["status"] == "skipped"]
        updated = [r for r in reports if r["status"] == "updated"]
        lines = [f"🆕 ĮKELTOS RINKOS ({Path(path).name}): {len(created)} sukurta, "
                 f"{len(skipped)} praleista, {len(errors)} klaidų", ""]
        lines += [f"✅ {r['title']}" for r in created]
        lines += [f"🖼️ {r['title']} (naujas paveikslėlis)" for r in updated]
        lines += [f"⏭️ {r['title']} (jau yra)" for r in skipped]
        lines += [f"❌ {r['title']}: {str(r['detail'])[:150]}" for r in errors]
        notify.send("\n".join(lines))
    return reports, ""
