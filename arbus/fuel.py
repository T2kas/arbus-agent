"""Daily fuel-price markets — the same shape as the weather bot, for the LEA
national daily average petrol (A95) / diesel price.

One bucketed market per fuel per day ("Vidutinė benzino A95 kaina Lietuvoje
2026 m. rugsėjo 23 d.?"), resolved from the ena.lt (Lietuvos energetikos
agentūra) bulletin published for that EXACT date, and the next day's market
created the same way — same image and rules, five price buckets around the
latest price, probabilities from a normal spread.

Correctness is money here, so the resolver is deliberately strict: it resolves
ONLY when it finds an LEA bulletin whose own stated date equals the market's
target date (never a different day's price), reads that fuel's national average,
and maps it to the bucket that contains it. If it cannot confirm the date, it
waits. Only the recurring DAILY markets are managed — ladders, "highest price
2026" and threshold markets are left untouched.

Pure parsing/mapping is split from the network fetchers so the decision logic
stays testable offline, the same discipline as weather.py and resolvers.py.
"""

from __future__ import annotations

import logging
import math
import re
from datetime import date, datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

from . import app as app_api, config, notify, resolvers
from .resolvers import UA, _LT_MONTHS
from .weather import bucket_probabilities, _LT_MONTH_GEN

log = logging.getLogger(__name__)

_PRICE_RE = re.compile(r"(\d)[.,](\d{2,3})")            # 1,919 / 2.230
_ISO_RE = re.compile(r"(20\d{2})-(\d{1,2})-(\d{1,2})")
_LT_DATE_RE = re.compile(r"(20\d{2})\s*m\.?\s*(" + "|".join(_LT_MONTHS) + r")\s+(\d{1,2})",
                         re.I)


# ── pure: prices, buckets ────────────────────────────────────────────────────

def _prices(text: str) -> list[float]:
    """Every €/l-style price in a string, as floats (1,919 → 1.919)."""
    return [float(f"{a}.{b}") for a, b in _PRICE_RE.findall(text or "")]


def parse_price_bucket(label: str) -> tuple[float | None, float | None]:
    """(low, high) inclusive €/l bounds for one outcome label; None = unbounded.

      "1,919 €/l arba mažiau"      → (None, 1.919)
      "Nuo 1,920 iki 1,930 €/l"    → (1.920, 1.930)
      "1,960 €/l arba daugiau"     → (1.960, None)
    """
    low = label.lower()
    nums = _prices(low)
    if any(w in low for w in ("daugiau", "aukštesn", "aukstesn", "viršij", "virsij")):
        return (nums[0] if nums else None), None
    if any(w in low for w in ("mažiau", "maziau", "žemesn", "zemesn")):
        return None, (nums[0] if nums else None)
    if "iki" in low and len(nums) >= 2:
        return nums[0], nums[1]
    if len(nums) >= 2:
        return min(nums), max(nums)
    if len(nums) == 1:
        return nums[0], nums[0]
    return None, None


def buckets_from_market(market: dict) -> list[dict]:
    out = []
    for o in (market.get("market_options") or market.get("options") or []):
        oid = str(app_api._pick(o, "id", "option_id", default=""))
        label = str(app_api._pick(o, "label", "name", "title", default=""))
        low, high = parse_price_bucket(label)
        out.append({"option_id": oid, "label": label, "low": low, "high": high})
    return out


def bucket_for_price(buckets: list[dict], price: float) -> dict | None:
    for b in buckets:
        low, high = b["low"], b["high"]
        if (low is None or price >= low) and (high is None or price <= high):
            return b
    best, best_d = None, None                            # nearest-bound fallback
    for b in buckets:
        for bound in (b["low"], b["high"]):
            if bound is None:
                continue
            d = abs(price - bound)
            if best_d is None or d < best_d:
                best, best_d = b, d
    return best


def _looks_like_price_buckets(options: list[str]) -> bool:
    """True when the options are €/l price ranges (not dates, not Taip/Ne)."""
    priced = 0
    for label in options:
        low = label.lower()
        if "taip" == low.strip() or "ne" == low.strip():
            return False
        if re.search(r"20\d{2}\s*m", low):               # a date option → a ladder
            return False
        if ("/l" in low or "eur" in low or "€" in low) and _prices(low):
            priced += 1
    return priced >= 3


# ── pure: which fuel / which day a market is about ───────────────────────────

def _single_date(text: str) -> str:
    m = _ISO_RE.search(text)
    if m:
        try:
            return date(int(m[1]), int(m[2]), int(m[3])).isoformat()
        except ValueError:
            return ""
    m = _LT_DATE_RE.search(text)
    if m:
        try:
            return date(int(m[1]), _LT_MONTHS[m[2].lower()], int(m[3])).isoformat()
        except ValueError:
            return ""
    return ""


def fuel_target(market: dict) -> tuple[str, str] | None:
    """(fuel_label, ISO date) for a DAILY average-price market, else None.

    fuel_label is 'benzinas' (A95 petrol) or 'dyzelinas', matching the keys the
    LEA parser returns. Excludes ladders, threshold (Taip/Ne) and 'highest 2026'
    markets — only a single-day bucketed average-price market qualifies."""
    title = app_api.question_of(market)
    rules = str(market.get("rules") or "")
    text = f"{title} {rules}".lower()
    if "vidutin" not in text:
        return None
    if "benzin" not in text and "dyzel" not in text and "a95" not in text:
        return None
    if any(w in text for w in ("aukščiaus", "auksciaus", "pasieks", "bent vien")):
        return None                                      # highest / threshold / "at least once"
    options = [str(app_api._pick(o, "label", "name", "title", default=""))
               for o in (market.get("market_options") or market.get("options") or [])]
    if not _looks_like_price_buckets(options):
        return None
    iso = _single_date(title) or _single_date(rules)
    if not iso:
        return None
    fuel = "benzinas" if ("benzin" in text or "a95" in text) else "dyzelinas"
    return fuel, iso


# ── network: the LEA price for an EXACT date ─────────────────────────────────

def _get(url: str, timeout: int = 20) -> str:
    r = requests.get(url, headers={"User-Agent": UA}, timeout=timeout)
    r.raise_for_status()
    r.encoding = "utf-8"
    return r.text


# LEA's daily bulletin lives at a URL that CARRIES the date: today it is
# /Naujiena/kdk-YYYYMMDD/ (earlier days used ndk-YYYYMMDD). The date in the URL
# is the reliable signal — far safer than parsing "rugsėjo 23 d." out of prose,
# which the bulletins often skip (they say "penktadienį"). So the resolver just
# fetches the URL for the exact date it needs.
_KDK_SLUG_RE = re.compile(r"/Naujiena/((?:kdk|ndk)-(20\d{2})(\d{2})(\d{2}))", re.I)


def _kdk_url(iso: str, prefix: str = "kdk") -> str:
    d = date.fromisoformat(iso)
    return f"https://www.ena.lt/Naujiena/{prefix}-{d.strftime('%Y%m%d')}/"


def _price(html: str, fuel: str) -> float | None:
    val = resolvers._fuel_prices(html).get(fuel)
    return float(val) if isinstance(val, (int, float)) and 0.3 < val < 5 else None


# The bulletin's own text: "Gruodžio 17 d. iki 10 val. iš degalinių gauti ..."
# and "... siekė 2,079 Eur/l, arba 0,89 proc. daugiau nei trečiadienį (gruodžio
# 16 d.), kai buvo 2,060 Eur/l". LEA published 2026-12-16…23 under descriptive
# slugs with no date in the URL, so the bot lost a week of prices, left markets
# unresolved and fell back to a stale weekday table.
_MONTHS_ALT = "|".join(_LT_MONTHS)
_OWN_DATE_RE = re.compile(rf"({_MONTHS_ALT})\s+(\d{{1,2}})\s+d\.\s+iki\s+10\s+val", re.I)
_PREV_RE = re.compile(
    r"vidutin\w*\s+(dyzelino|benzino)\s+kaina\s+(?:siek[ėe]|sudar[ėe])\s+\d[.,]\d+\s*Eur/l"
    rf"[^()]{{0,90}}\(({_MONTHS_ALT})\s+(\d{{1,2}})\s+d\.\)[^()]{{0,25}}?buvo\s+(\d[.,]\d+)", re.I)
_SITEMAP_RE = re.compile(
    r"<loc>(https://www\.ena\.lt/Naujiena/[^<]+)</loc>\s*<lastmod>(\d{4}-\d{2}-\d{2})")
_FUEL_SLUG_RE = re.compile(r"/(?:kdk|ndk)-|vidutin\w*-kain|(?:benzin|dyzelin)\w*.*kain", re.I)
# LEA re-saves a post a day or two later at most; a wider window only costs fetches.
_SITEMAP_LASTMOD_DAYS = 5


def _plain(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html).replace("&nbsp;", " "))


def _near_iso(month: str, day: str, near: date) -> str:
    """ISO date of "<month> <day> d." in the year that puts it closest to `near`."""
    out = []
    for y in (near.year - 1, near.year, near.year + 1):
        try:
            out.append(date(y, _LT_MONTHS[month.lower()], int(day)))
        except ValueError:
            continue
    return min(out, key=lambda d: abs((d - near).days)).isoformat() if out else ""


def bulletin_own_date(html: str, near: date) -> str:
    """The day a bulletin is about, read from its text ("" if it does not say)."""
    m = _OWN_DATE_RE.search(_plain(html))
    return _near_iso(m[1], m[2], near) if m else ""


def bulletin_previous(html: str, near: date) -> dict[str, dict[str, float]]:
    """{iso: {fuel: price}} of the earlier bulletin this one compares itself to."""
    out: dict[str, dict[str, float]] = {}
    for word, month, day, num in _PREV_RE.findall(_plain(html)):
        iso, val = _near_iso(month, day, near), float(num.replace(",", "."))
        if iso and 0.3 < val < 5:
            fuel = "benzinas" if word.lower() == "benzino" else "dyzelinas"
            out.setdefault(iso, {})[fuel] = val
    return out


def _sitemap_candidates(sitemap: str, target_iso: str) -> list[str]:
    """Fuel bulletin URLs last saved on `target_iso` or a few days after it."""
    t = date.fromisoformat(target_iso)
    hits = [(lm, url) for url, lm in _SITEMAP_RE.findall(sitemap)
            if _FUEL_SLUG_RE.search(url)
            and 0 <= (date.fromisoformat(lm) - t).days <= _SITEMAP_LASTMOD_DAYS]
    return [url for _, url in sorted(hits)]


_URL_ISO: dict[str, str] = {}          # bulletin URL -> the date its price is for


def lea_price_for_date(target_iso: str, fuel: str,
                       lookback: int | None = None) -> tuple[float | None, str]:
    """(price, source_url) for `fuel` on the EXACT `target_iso`, or (None, '') if
    not published yet. The date comes from the bulletin's dated URL or, for a
    post without one, from its own text; a text that names another day is
    refused, so a different day's price can never be returned."""
    near = date.fromisoformat(target_iso)
    # 1) the dated bulletin URL directly (the date is in the URL).
    for prefix in ("kdk", "ndk"):
        url = _kdk_url(target_iso, prefix)
        try:
            html = _get(url)
        except Exception:                                # noqa: BLE001 — 404 = not published
            continue
        price = _price(html, fuel)
        if price is not None and bulletin_own_date(html, near) in ("", target_iso):
            _URL_ISO[url] = target_iso
            return price, url
    # 2) any other fuel bulletin saved around that day whose text names the day.
    try:
        sitemap = _get("https://www.ena.lt/sitemap.xml")
    except Exception as exc:                             # noqa: BLE001
        log.warning("fuel: sitemap fetch failed: %s", exc)
        return None, ""
    for url in _sitemap_candidates(sitemap, target_iso):
        try:
            html = _get(url)
        except Exception:                                # noqa: BLE001
            continue
        price = _price(html, fuel)
        if price is not None and bulletin_own_date(html, near) == target_iso:
            _URL_ISO[url] = target_iso
            return price, url
    return None, ""


def latest_lea_price(fuel: str, now: datetime | None = None) -> tuple[float | None, str]:
    """The most recent published `fuel` average (the creation forecast) — walk
    back day by day from today over the dated bulletin URLs until one has data."""
    today = (now or datetime.now(timezone.utc)).astimezone(_tz()).date()
    for n in range(0, 8):
        iso = (today - timedelta(days=n)).isoformat()
        price, url = lea_price_for_date(iso, fuel)
        if price is not None:
            return price, url
    return None, ""


# ── publication days: LEA posts no bulletin on weekends / public holidays ─────

def _easter(year: int) -> date:
    """Western Easter Sunday (anonymous Gregorian algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _lt_holidays(year: int) -> set[date]:
    fixed = [(1, 1), (2, 16), (3, 11), (5, 1), (6, 24), (7, 6), (8, 15),
             (11, 1), (11, 2), (12, 24), (12, 25), (12, 26)]
    days = {date(year, m, d) for m, d in fixed}
    days.add(_easter(year) + timedelta(days=1))          # Easter Monday
    return days


def is_publication_day(d: date) -> bool:
    """LEA publishes the daily average only on working days — verified: Fri
    2026-09-25 has a kdk- bulletin, Sat 26 / Sun 27 are 404 (and the archive
    jumps Friday → Monday). A market for any other day can never resolve."""
    return d.weekday() < 5 and d not in _lt_holidays(d.year)


def next_publication_days(after: date, n: int) -> list[date]:
    out, d = [], after
    while len(out) < n:
        d += timedelta(days=1)
        if is_publication_day(d):
            out.append(d)
    return out


# ── market creation: forecast → buckets → probabilities ──────────────────────

FUELS = {
    "benzinas": {"gen": "benzino A95", "loc": "benzino A95"},
    "dyzelinas": {"gen": "dyzelino", "loc": "dyzelino"},
}

# The picture every daily fuel market carried from October to 2026-11-06; used
# only when no earlier fuel market with a picture can be read.
_IMG = "https://crwtwtwljqypvgvvfmyo.supabase.co/storage/v1/object/public/market-images/3686a8dc-a32c-459b-af52-55089933ee92/"
DEFAULT_IMAGES = {
    "benzinas": _IMG + "6378f59a-c3fe-4aaf-a6fd-cf5e7355a5b1.jpg",
    "dyzelinas": _IMG + "454209f0-161b-4c1b-ab6c-eab923b60d11.jpg",
}


def _fmt(price: float) -> str:
    return f"{price:.3f}".replace(".", ",")


def bucket_width(sigma: float) -> float:
    """1, 2 or 3 cents: wide enough that the middle bucket is not a long shot
    when the spread is large (a market made two days ahead has σ ≈ 3 ct)."""
    return min(3, max(1, round(sigma / 0.0135))) / 100


def build_buckets(forecast: float, width: float = 0.01) -> list[dict]:
    """Five contiguous €/l buckets `width` wide (1 ct by default), the middle
    one centred on the forecast, matching the app's label style."""
    b, w = round(forecast, 2), width
    edges = [round(b + k * w - 0.001, 3) for k in (-1.5, -0.5, 0.5, 1.5)]  # inclusive label bounds
    bnds = [b + k * w - 0.0005 for k in (-1.5, -0.5, 0.5, 1.5)]            # probability boundaries
    return [
        {"label": f"{_fmt(edges[0] - 0.001)} €/l arba mažiau", "lo": None, "hi": bnds[0]},
        {"label": f"Nuo {_fmt(edges[0])} iki {_fmt(edges[1])} €/l", "lo": bnds[0], "hi": bnds[1]},
        {"label": f"Nuo {_fmt(edges[1] + 0.001)} iki {_fmt(edges[2])} €/l", "lo": bnds[1], "hi": bnds[2]},
        {"label": f"Nuo {_fmt(edges[2] + 0.001)} iki {_fmt(edges[3])} €/l", "lo": bnds[2], "hi": bnds[3]},
        {"label": f"{_fmt(edges[3] + 0.001)} €/l arba daugiau", "lo": bnds[3], "hi": None},
    ]


def _lt_date_text(d: date) -> str:
    return f"{d.year} m. {_LT_MONTH_GEN[d.month]} {d.day} d."


def _rules_text(fuel: str, date_text: str) -> str:
    name = FUELS[fuel]["gen"]
    return (
        f"Rinka bus išspręsta pagal Lietuvos energetikos agentūros paskelbtą "
        f"{date_text} nacionalinę vidutinę {name} kainą.\n\n"
        "Naudojamas visų duomenis pateikusių Lietuvos degalinių tos dienos kainų "
        "vidurkis (apie 10:00 val.). Atskirų degalinių, tinklų, miestų, "
        "savivaldybių, mažiausia, didžiausia ir didmeninė kaina neįskaitomos. "
        + ("Kitų benzino rūšių kainos nenaudojamos.\n\n" if fuel == "benzinas" else "\n")
        + "Kiekviena nurodyta kainos riba yra atskira baigtis; laimi ta, į kurios "
        "intervalą patenka oficiali tos dienos vidutinė kaina.\n\n"
        "Jeigu tos dienos oficialus vidurkis nepaskelbiamas, rinka sprendžiama jį "
        "paskelbus; jeigu duomenys vėliau pataisomi, naudojama naujausia oficiali "
        "reikšmė. Rezultato šaltinis — Lietuvos energetikos agentūra (ena.lt)."
    )


def _context_text(fuel: str, forecast: float, d: date | None = None) -> str:
    name = FUELS[fuel]["loc"]
    cycle = (" Antradieniais degalinių kainos Lietuvoje dažniausiai šokteli aukštyn, "
             "o likusią savaitės dalį pamažu slenka žemyn." if d and d.weekday() == 1 else "")
    return (
        f"Degalų kainos Lietuvoje kinta beveik kasdien. Paskutinė paskelbta "
        f"vidutinė {name} kaina — apie {_fmt(forecast)} €/l, bet net kelių centų "
        f"pokytis per dieną gali pakeisti galutinę baigtį.{cycle}"
    )


# ── recent weekday cycle, re-fitted every day from the bulletins themselves ───
#
# The weekly cycle is not stable: the Tuesday jump was +8.7 ct in May and
# +4.4 ct in October, Friday went from −2.4 ct to +0.6 ct, and the spread of
# each weekday shrank from 2–4 ct to ~0.5–1 ct. A table fitted once goes stale
# and anyone who simply watches the last few weeks beats it. So the bot keeps
# the LEA averages in its state and re-fits (median change, sd) per weekday on
# the last FUEL_RECENT_WEEKS weeks. Walk-forward test on 2026-04 → 10-30 (log
# density at the real price, lower = better): static table 2.257 → 12-week
# window 2.150 (2.218 → 2.093 on the later half).

HISTORY_KEEP_WEEKS = 13        # the period-max simulation measures weekly swings on ~12 weeks


def t_cdf(z: float, df: float | None = None) -> float:
    """P(T <= z) for Student-t with `df` degrees of freedom (config.FUEL_T_DF;
    0 = standard normal). Closed forms for the usual small df, else Simpson."""
    df = config.FUEL_T_DF if df is None else df
    if not df or df > 200:
        return _phi(z)
    if df == 4:
        u = z / math.sqrt(4 + z * z)
        return 0.5 + 0.75 * u - 0.25 * u ** 3
    if df == 3:
        return 0.5 + (math.atan(z / math.sqrt(3)) + z * math.sqrt(3) / (3 + z * z)) / math.pi
    c = math.exp(math.lgamma((df + 1) / 2) - math.lgamma(df / 2)) / math.sqrt(df * math.pi)
    n, a = 400, abs(z)
    hstep = a / n
    f = [c * (1 + (k * hstep) ** 2 / df) ** (-(df + 1) / 2) for k in range(n + 1)]
    area = hstep / 3 * (f[0] + f[-1] + 4 * sum(f[1:-1:2]) + 2 * sum(f[2:-1:2]))
    return 0.5 + area if z >= 0 else 0.5 - area


def round_pcts(exact: list[float]) -> list[int]:
    """Integer percentages, each >= 1, summing to 100 (the app's rule)."""
    pct = [max(int(math.floor(x)), 1) for x in exact]
    order = sorted(range(len(exact)), key=lambda i: exact[i] - math.floor(exact[i]), reverse=True)
    i = 0
    while sum(pct) < 100:
        pct[order[i % len(order)]] += 1
        i += 1
    while sum(pct) > 100:
        big = max(range(len(pct)), key=lambda k: pct[k])
        if pct[big] <= 1:
            break
        pct[big] -= 1
    return pct


def fuel_bucket_probabilities(mu: float, buckets: list[dict], sigma: float) -> list[int]:
    """Like weather.bucket_probabilities (buckets with "lo"/"hi" boundaries) but
    with the fat-tailed t_cdf."""
    w = []
    for b in buckets:
        lo = t_cdf((b["lo"] - mu) / sigma) if b["lo"] is not None else 0.0
        hi = t_cdf((b["hi"] - mu) / sigma) if b["hi"] is not None else 1.0
        w.append(max(hi - lo, 0.0))
    tot = sum(w) or 1.0
    return round_pcts([x * 100 / tot for x in w])


def _bulletin_fetcher():
    """fetch(iso) -> both fuels' LEA averages for the EXACT date, or {}: the dated
    URL, else a bulletin without a date in its URL, matched by its text. The
    sitemap is read at most once. `fetch.previous` collects the earlier day's
    prices each bulletin quotes, which fill days LEA has no page for."""
    pages: dict[str, str] = {}
    sitemap: list[str] = []

    def read(url: str) -> str:
        if url not in pages:
            try:
                pages[url] = _get(url)
            except Exception:                            # noqa: BLE001 — 404 = no bulletin
                pages[url] = ""
        return pages[url]

    def fetch(iso: str) -> dict[str, float]:
        near = date.fromisoformat(iso)

        def prices(url: str, dated: bool) -> dict[str, float]:
            html = read(url)
            got = {f: p for f in FUELS if (p := _price(html, f)) is not None} if html else {}
            if not got or bulletin_own_date(html, near) not in ((iso, "") if dated else (iso,)):
                return {}
            for d, v in bulletin_previous(html, near).items():
                fetch.previous.setdefault(d, {}).update(v)
            return got

        for prefix in ("kdk", "ndk"):
            got = prices(_kdk_url(iso, prefix), True)
            if got:
                return got
        if not sitemap:
            try:
                sitemap.append(_get("https://www.ena.lt/sitemap.xml"))
            except Exception as exc:                     # noqa: BLE001
                log.warning("fuel: sitemap fetch failed: %s", exc)
                sitemap.append("")
        for url in _sitemap_candidates(sitemap[0], iso):
            got = prices(url, False)
            if got:
                return got
        return {}

    fetch.previous = {}
    return fetch


def bulletin_prices(iso: str) -> dict[str, float]:
    """Both fuels' LEA averages for the EXACT date, or {}."""
    return _bulletin_fetcher()(iso)


def update_history(state: dict, today: date, weeks: int | None = None,
                   fetch=None) -> dict:
    """Fill state["_fuel_hist"] = {iso: {fuel: price}} for the publication days
    of the last `weeks` weeks (fetching only the missing ones; a day still
    missing after 3 days is kept as {} and looked for again once a day). A day
    without a page of its own is filled from the next bulletin, which quotes it."""
    weeks = config.FUEL_RECENT_WEEKS if weeks is None else weeks
    fetch = fetch or _bulletin_fetcher()
    hist = state.setdefault("_fuel_hist", {})
    start = today - timedelta(days=7 * max(weeks, HISTORY_KEEP_WEEKS) + 7)
    for iso in [k for k in hist if k < start.isoformat()]:
        del hist[iso]
    retry_holes = state.get("_fuel_hist_retry") != today.isoformat()
    state["_fuel_hist_retry"] = today.isoformat()
    d = start
    while d <= today:
        iso = d.isoformat()
        if is_publication_day(d) and (iso not in hist or (retry_holes and not hist[iso])):
            try:
                got = fetch(iso)
            except Exception as exc:                     # noqa: BLE001
                log.warning("fuel history %s: %s", iso, exc)
                got = {}
            if got or (today - d).days >= 3:
                hist[iso] = got
        d += timedelta(days=1)
    for iso, got in getattr(fetch, "previous", {}).items():
        if (start.isoformat() <= iso < today.isoformat() and not hist.get(iso)
                and is_publication_day(date.fromisoformat(iso)) and all(f in got for f in FUELS)):
            hist[iso] = dict(got)
    return hist


def recent_weekday_model(hist: dict, target: date, weeks: int | None = None) -> dict:
    """{weekday: (typical change €/l, sd)} from consecutive bulletins (only a
    weekend in between, never a holiday) before `target`, both fuels pooled. A
    change's weight halves every FUEL_HALFLIFE_WEEKS, and changes far from the
    rest count less (Student-t weights), so the newest weeks lead while a missing
    bulletin only thins the data. The old 4-week median needed 5 changes per
    weekday: one missing week dropped it to the static table (+6.25 ct for
    Tuesday 2026-12-29 when the market moved +4.4). A weekday with too few
    changes in the whole window still keeps its FUEL_WEEKDAY_MODEL entry."""
    weeks = max(config.FUEL_RECENT_WEEKS, HISTORY_KEEP_WEEKS) if weeks is None else weeks
    lo = (target - timedelta(days=7 * weeks)).isoformat()
    days = sorted(k for k, v in hist.items() if v and lo <= k < target.isoformat())
    changes: dict[int, list[tuple[float, float]]] = {}
    for a, b in zip(days, days[1:]):
        da, db = date.fromisoformat(a), date.fromisoformat(b)
        if any((da + timedelta(days=i)).weekday() < 5 for i in range(1, (db - da).days)):
            continue                                     # a working day (holiday/missing) in between
        weight = 0.5 ** ((target - db).days / 7 / config.FUEL_HALFLIFE_WEEKS)
        for f in FUELS:
            if f in hist[a] and f in hist[b]:
                changes.setdefault(db.weekday(), []).append((weight, hist[b][f] - hist[a][f]))
    model = dict(config.FUEL_WEEKDAY_MODEL)
    for wd, v in changes.items():
        if len(v) < config.FUEL_RECENT_MIN_CHANGES:
            continue
        tot = sum(w for w, _ in v)
        mu = sum(w * x for w, x in v) / tot
        for _ in range(5):
            sd = max(math.sqrt(sum(w * (x - mu) ** 2 for w, x in v) / tot), 0.004)
            rw = [(w * 5 / (4 + ((x - mu) / sd) ** 2), x) for w, x in v]
            mu = sum(w * x for w, x in rw) / sum(w for w, _ in rw)
        # effective sample size, for the usual n/(n-1) correction
        n_eff = max(tot ** 2 / sum(w * w for w, _ in v), 2.0)
        sd = math.sqrt(sum(w * (x - mu) ** 2 for w, x in v) / tot * n_eff / (n_eff - 1))
        model[wd] = (round(mu, 4), round(max(sd, config.FUEL_SIGMA_FLOOR), 4))
    return model


def drift_and_sigma(target: date, base: date | None = None,
                    model: dict | None = None) -> tuple[float, float]:
    """Expected change €/l from the base bulletin's price to the target day's,
    and its σ. Each weekday's (drift, σ) in FUEL_WEEKDAY_MODEL is the change
    from the PREVIOUS bulletin (Monday's covers the weekend). When working days
    in between have no bulletin (a public holiday — e.g. Monday 2 Nov 2026,
    Vėlinės, made Tuesday's market start from Friday's price), their drifts are
    added too and the σ's combined."""
    model = model or config.FUEL_WEEKDAY_MODEL
    days = [target]
    if base is not None and base < target:
        days = [base + timedelta(days=i) for i in range(1, (target - base).days + 1)]
        days = [x for x in days if x.weekday() < 5] or [target]
    drift = sum(model.get(x.weekday(), (0.0, config.FUEL_FORECAST_SIGMA))[0] for x in days)
    var = sum(model.get(x.weekday(), (0.0, config.FUEL_FORECAST_SIGMA))[1] ** 2 for x in days)
    return drift, math.sqrt(var)


def market_spec(fuel: str, target_iso: str, image_url: str,
                forecast: float, tz: ZoneInfo, base: date | None = None,
                model: dict | None = None) -> dict:
    d = date.fromisoformat(target_iso)
    drift, sigma = drift_and_sigma(d, base, model)
    expected = forecast + drift              # weekly pump-price cycle (Tuesday jump)
    buckets = build_buckets(expected, bucket_width(sigma))
    pcts = fuel_bucket_probabilities(expected, buckets, sigma)
    # Closes late on the LAST PUBLICATION DAY BEFORE the market's date (Monday's
    # market on Friday): LEA's own live map (degalukainos.ena.lt) shows each
    # station's price as it is submitted before 10:00, plus voluntary real-time
    # updates (also at weekends), so a market open on the morning — or over the
    # weekend — before its date can be read off the map.
    close_day = close_day_of(d) if config.FUEL_CLOSE_DAYS_BEFORE > 0 else d
    closes_at = datetime.combine(
        close_day, dtime(hour=config.FUEL_CLOSE_HOUR, minute=config.FUEL_CLOSE_MINUTE), tzinfo=tz)
    return {
        "fuel": fuel,
        "date": target_iso,
        "title": f"Vidutinė {FUELS[fuel]['gen']} kaina Lietuvoje {_lt_date_text(d)}?",
        "subtitle": _lt_date_text(d),
        "category": config.FUEL_CATEGORY,
        "image_url": image_url or config.FUEL_IMAGE,
        "liquidity": config.FUEL_LIQUIDITY,
        "rules": _rules_text(fuel, _lt_date_text(d)),
        "context": _context_text(fuel, forecast, d),
        "options": [{"label": b["label"], "probability": p} for b, p in zip(buckets, pcts)],
        "closes_at": closes_at.isoformat(),
        "forecast": forecast,
    }


# ── planning / creating (mirrors weather.plan_new_markets) ───────────────────

def _tz() -> ZoneInfo:
    return ZoneInfo(config.WEATHER_TZ)


def plan_new_markets(rows: list[dict], now: datetime, tz: ZoneInfo,
                     *, skip_existing: bool = True,
                     horizon: int | None = None,
                     forecasts: dict | None = None,
                     state: dict | None = None,
                     image_rows: list[dict] | None = None) -> list[dict]:
    """Specs for the daily fuel markets that should exist over the horizon. The
    newest image of an existing fuel market is reused per fuel. `rows` holds only
    open markets, and the previous fuel market is usually resolved by the time
    the next one is made, so `image_rows` (newest-first, resolved ones included)
    is searched too; failing both, DEFAULT_IMAGES."""
    horizon = config.FUEL_HORIZON_DAYS if horizon is None else horizon
    today = now.astimezone(tz).date()
    have: set[tuple[str, str]] = set()
    images: dict[str, str] = {}
    for m in rows:
        tgt = fuel_target(m)
        if not tgt:
            continue
        have.add(tgt)
        img = str(m.get("image_url") or "")
        if img and tgt[0] not in images:
            images[tgt[0]] = img
    for m in image_rows or []:
        tgt = fuel_target(m)
        img = str(m.get("image_url") or "") if tgt else ""
        if img and tgt[0] not in images:
            images[tgt[0]] = img
    for fuel_key, img in DEFAULT_IMAGES.items():
        images.setdefault(fuel_key, img)
    hist = {}
    if state is not None and config.FUEL_RECENT_WEEKS > 0:
        try:
            hist = update_history(state, today)
        except Exception as exc:                         # noqa: BLE001 — fall back to the table
            log.warning("fuel history update failed: %s", exc)
    specs = []
    for fuel in FUELS:
        forecast, base = (forecasts or {}).get(fuel), None
        if forecast is None:
            forecast, url = latest_lea_price(fuel)
            m = re.search(r"(?:kdk|ndk)-(20\d{2})(\d{2})(\d{2})", url or "")
            base = date(int(m[1]), int(m[2]), int(m[3])) if m else None
            if (url or "") in _URL_ISO:                  # the text's date, also without one in the URL
                base = date.fromisoformat(_URL_ISO[url])
        if forecast is None:
            continue
        # Only days LEA actually publishes: Friday's run creates MONDAY's market.
        for d in next_publication_days(today, horizon):
            iso = d.isoformat()
            if skip_existing and (fuel, iso) in have:
                continue
            if config.FUEL_SKIP_AFTER_GAP and base is not None and _has_gap(base, d, today):
                # A working day without a bulletin in between (a holiday, or
                # today's bulletin not out yet): the price has moved unseen for a
                # day while the live map may already show it — no market. A
                # FUTURE working day in between is fine (the market made two
                # days ahead): its bulletin rebases the market that morning.
                log.info("fuel %s %s: base bulletin %s is not the previous working day — skipped",
                         fuel, iso, base)
                continue
            model = recent_weekday_model(hist, d) if hist else None
            spec = market_spec(fuel, iso, images.get(fuel, ""), forecast, tz, base, model)
            if datetime.fromisoformat(spec["closes_at"]) <= now + timedelta(hours=1):
                log.info("fuel %s %s: too late to open (closes %s)", fuel, iso, spec["closes_at"])
                continue
            specs.append(spec)
    return specs


def _has_gap(base: date, target: date, today: date) -> bool:
    """True when a working day between the base bulletin and `target` has no
    bulletin: a holiday, or a day up to today whose bulletin is not out."""
    for i in range(1, (target - base).days):
        x = base + timedelta(days=i)
        if x.weekday() < 5 and (x <= today or not is_publication_day(x)):
            return True
    return False


def close_day_of(d: date) -> date:
    """The last LEA publication day before `d` — when d's market closes."""
    c = d - timedelta(days=1)
    while not is_publication_day(c):
        c -= timedelta(days=1)
    return c


def _created_message(spec: dict) -> str:
    opts = " · ".join(f"{o['probability']}% {o['label']}" for o in spec["options"])
    return "\n".join([
        "⛽ SUKURTA DEGALŲ RINKA",
        "",
        f"· {spec['title']}",
        f"  Prognozė ~{_fmt(spec['forecast'])} €/l | likvidumas {spec['liquidity']} | "
        f"uždaroma {spec['closes_at'][:16].replace('T', ' ')}",
        f"  {opts}",
    ])


def create_markets(specs: list[dict], *, alert: bool, do_create: bool) -> list[dict]:
    reports = []
    for s in specs:
        if not do_create:
            reports.append({"status": "would-create", "fuel": s["fuel"], "date": s["date"],
                            "forecast": s["forecast"], "options": s["options"],
                            "title": s["title"]})
            continue
        ok, detail = app_api.create_market(s)
        if ok and alert:
            notify.send(_created_message(s))
        elif not ok and alert:
            notify.send(f"⚠️ DEGALŲ RINKA: nepavyko sukurti — {detail[:180]}")
        reports.append({"status": "created" if ok else "error", "fuel": s["fuel"],
                        "date": s["date"], "detail": detail, "title": s["title"],
                        "forecast": s["forecast"], "options": s["options"]})
    return reports


# ── resolution ───────────────────────────────────────────────────────────────

def _resolved_message(market: dict, bucket: dict, price: float, fuel: str, url: str) -> str:
    return "\n".join([
        "⛽ DEGALŲ RINKA IŠSPRĘSTA",
        "",
        f"· {app_api.question_of(market)}",
        f"  💶 Vidutinė {FUELS[fuel]['loc']} kaina: {_fmt(price)} €/l",
        f"  🏆 Laimi: {bucket.get('label')}",
        f"  🔗 {url}",
    ])


def resolve_markets(rows: list[dict], now: datetime, tz: ZoneInfo, state: dict,
                    *, alert: bool, do_resolve: bool) -> tuple[list[dict], bool]:
    """Resolve daily fuel markets once the LEA bulletin for their EXACT date is
    published. Resolves only on a confirmed date+price; never guesses."""
    reports, changed = [], False
    today = now.astimezone(tz).date().isoformat()
    for m in rows:
        if app_api.winning_option_of(m) or app_api.status_of(m) in config.APP_SETTLED_STATUSES:
            continue
        tgt = fuel_target(m)
        if not tgt:
            continue
        fuel, iso = tgt
        if iso > today:                                  # the day has not happened yet
            continue
        mid = app_api.market_id_of(m)
        st = state.setdefault(mid, {})
        if st.get("resolved") or st.get("fuel_alerted"):
            continue
        if not is_publication_day(date.fromisoformat(iso)):
            # LEA publishes nothing for weekends/holidays, so the rules' source
            # never appears. Do NOT guess with another day's price — flag once.
            if alert:
                notify.send(
                    "⚠️ DEGALŲ RINKA — REIKIA ADMINO\n\n"
                    f"· {app_api.question_of(m)}\n"
                    f"  {iso} yra savaitgalis / šventė — LEA tą dieną vidurkio "
                    "neskelbia, todėl pagal taisykles rinkos išspręsti negalima. "
                    "Atšauk (grąžink statymus) arba išspręsk rankiniu būdu.")
            st["fuel_alerted"] = True
            reports.append({"status": "error", "market_id": mid,
                            "reason": "no LEA bulletin on weekends/holidays"})
            changed = True
            continue
        try:
            price, url = lea_price_for_date(iso, fuel)
        except Exception as exc:                         # noqa: BLE001
            log.warning("fuel resolve %s failed: %s", mid, exc)
            continue
        if price is None:                                # not published yet — wait
            continue
        buckets = buckets_from_market(m)
        bucket = bucket_for_price(buckets, price)
        if not bucket or not bucket.get("option_id"):
            if alert:
                notify.send(f"⚠️ DEGALŲ RINKA: kainai {_fmt(price)} €/l nerasta baigtis "
                            f"— {app_api.question_of(m)}")
            st["fuel_alerted"] = True
            reports.append({"status": "error", "market_id": mid, "reason": "no bucket"})
            changed = True
            continue
        label = bucket.get("label")
        if not do_resolve:
            reports.append({"status": "would-resolve", "market_id": mid, "option": label,
                            "note": f"{_fmt(price)} €/l ({fuel})"})
            continue
        ok, detail = app_api.resolve_market(mid, bucket["option_id"])
        if ok:
            st.update({"resolved": True, "resolved_option_id": bucket["option_id"],
                       "resolved_label": label, "resolved_price": price,
                       "resolved_at": now.isoformat(), "resolved_source": url})
            changed = True
            if alert:
                notify.send(_resolved_message(m, bucket, price, fuel, url))
            reports.append({"status": "resolved", "market_id": mid, "option": label,
                            "via": "fuel"})
        else:
            if alert:
                notify.send(f"⚠️ DEGALŲ RINKA: nepavyko resolvinti ({detail[:150]}) — "
                            f"{app_api.question_of(m)}")
            reports.append({"status": "error", "market_id": mid, "reason": f"resolve: {detail}"})
    return reports, changed


# ── two-day markets: morning pause + rebase on the eve's bulletin ────────────
# Since 2026-12-04 a market for day D opens on D-2 (~12:00, right after that
# day's bulletin) and closes 18:00 on D-1, so players get an evening to bet
# (they complained the 12:00–18:00 same-day window was too short). It is priced
# from D-2's bulletin with two days of drift. On D-1 two things guard it:
#   • from FUEL_MORNING_FREEZE_HOUR the market is paused: stations submit D-1's
#     prices before 10:00 and LEA's live map shows them before the bulletin;
#   • once D-1's bulletin is out, the bot reopens it and shifts the prices by
#     how much the model moved (D-2 base → D-1 base) — never undoing players'
#     own moves, the same rule as the weather repricing.

def _phi(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _bucket_probs(mu: float, sigma: float, buckets: list[dict]) -> list[float]:
    """Exact % per market bucket (label bounds are inclusive to 0,001 €/l)."""
    w = []
    for b in buckets:
        lo = t_cdf((b["low"] - 0.0005 - mu) / sigma) if b["low"] is not None else 0.0
        hi = t_cdf((b["high"] + 0.0005 - mu) / sigma) if b["high"] is not None else 1.0
        w.append(max(hi - lo, 0.0))
    tot = sum(w) or 1.0
    return [x * 100 / tot for x in w]


def _created_day(market: dict, tz: ZoneInfo) -> date | None:
    raw = str(market.get("created_at") or "")
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(tz).date()
    except ValueError:
        return None


def _closes(market: dict) -> datetime | None:
    raw = str(market.get("closes_at") or "")
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")) if raw else None
    except ValueError:
        return None


def _open_buckets(market: dict) -> list[dict]:
    return [b for b in buckets_from_market(market)
            if b["option_id"] and not any(
                str(o.get("id")) == b["option_id"] and o.get("resolved_outcome")
                for o in market.get("market_options") or [])]


def rebase_target(market: dict, target: date, base_price: float, base_day: date,
                  model: dict | None) -> dict | None:
    """{option_id: model %} for the open buckets from `base_day`'s bulletin."""
    buckets = _open_buckets(market)
    if len(buckets) < 2 or any(b["low"] is None and b["high"] is None for b in buckets):
        return None
    drift, sigma = drift_and_sigma(target, base_day, model)
    return {b["option_id"]: p for b, p in zip(buckets, _bucket_probs(base_price + drift, sigma, buckets))}


def shift_prices(market: dict, reference: dict, target: dict, min_pp: float = 1.0) -> dict | None:
    """Current price + (new model target − `reference`), the reference being the
    bot's last target (or the opening price): only the MODEL's change moves the
    price, the players' moves stay. None when nothing moves >= `min_pp`."""
    ids = list(target)
    if not ids or not all(i in reference for i in ids):
        return None
    cur = {str(o.get("id")): float(o.get("probability") or 0)
           for o in market.get("market_options") or []}
    share = sum(cur.get(i, 0) for i in ids) or 100.0
    ref_sum = sum(reference[i] for i in ids) or 1.0
    tgt_sum = sum(target[i] for i in ids) or 1.0
    delta = [target[i] * share / tgt_sum - reference[i] * share / ref_sum for i in ids]
    if max(abs(x) for x in delta) < min_pp:
        return None
    new = [max(cur.get(i, 0) + d, 1.0) for i, d in zip(ids, delta)]
    tot = sum(new)
    return {i: round(x * share / tot, 2) for i, x in zip(ids, new)}


def rebase_prices(market: dict, fuel: str, target: date, base_price: float,
                  base_day: date, opening: dict, model: dict | None) -> dict | None:
    """New {option_id: %} for the open options: current price + (model target
    from `base_day`'s bulletin − `opening`, i.e. the reference price: the bot's
    last target, else the opening price). None when the market's buckets cannot
    be read or nothing would move ≥1 pp."""
    tgt = rebase_target(market, target, base_price, base_day, model)
    return shift_prices(market, opening, tgt) if tgt else None


def rebase_markets(rows: list[dict], now: datetime, tz: ZoneInfo, state: dict,
                   *, alert: bool, do_resolve: bool) -> tuple[list[dict], bool]:
    """On the close day of a market made the day before: pause it in the
    morning until that day's bulletin is out, then reprice and reopen it."""
    reports, changed = [], False
    if not (do_resolve and config.ARBUS_WRITE_KEY):
        return reports, changed
    local = now.astimezone(tz)
    today = local.date()
    prices: dict[str, dict] = {}
    for m in rows:
        if app_api.winning_option_of(m) or app_api.status_of(m) in config.APP_SETTLED_STATUSES:
            continue
        tgt = fuel_target(m)
        if not tgt:
            continue
        fuel, iso = tgt
        d = date.fromisoformat(iso)
        if not is_publication_day(d) or close_day_of(d) != today:
            continue
        created = _created_day(m, tz)
        if created is None or created >= today:          # already priced from today's bulletin
            continue
        closes = _closes(m)
        if closes is not None and now >= closes:
            continue
        mid = app_api.market_id_of(m)
        st = state.setdefault(mid, {})
        if st.get("fuel_rebased") == today.isoformat():
            continue
        tiso = today.isoformat()
        if tiso not in prices:
            hist = state.get("_fuel_hist") or {}
            prices[tiso] = hist.get(tiso) or {}
            if not prices[tiso]:
                try:
                    prices[tiso] = bulletin_prices(tiso)
                except Exception as exc:                 # noqa: BLE001
                    log.warning("fuel rebase: bulletin %s: %s", tiso, exc)
                    prices[tiso] = {}
        price = prices[tiso].get(fuel)
        if price is None:
            # bulletin not out yet: pause from the morning (the live map fills up)
            if (config.FUEL_MORNING_FREEZE_HOUR > 0 and local.hour >= config.FUEL_MORNING_FREEZE_HOUR
                    and not st.get("fuel_frozen") and app_api.status_of(m) == "open"):
                ok, detail = app_api.freeze_market(mid)
                if ok:
                    st["fuel_frozen"] = now.isoformat()
                    reports.append({"status": "paused", "market_id": mid, "via": "fuel"})
                    log.info("fuel %s: paused until the %s bulletin", mid, tiso)
                else:
                    log.warning("fuel pause %s failed: %s", mid, detail)
                    if alert and not st.get("fuel_freeze_alerted"):
                        notify.send(f"⚠️ DEGALŲ RINKA: nepavyko pristabdyti ryte ({detail[:150]}) "
                                    f"— {app_api.question_of(m)}")
                        st["fuel_freeze_alerted"] = True
                changed = True
            continue
        if st.get("fuel_frozen"):
            ok, detail = app_api.unfreeze_market(mid)
            if not ok:
                log.warning("fuel unpause %s failed: %s", mid, detail)
                if alert and st.get("fuel_unfreeze_alerted") != tiso:
                    notify.send(f"⚠️ DEGALŲ RINKA: nepavyko atidaryti po biuletenio "
                                f"({detail[:150]}) — {app_api.question_of(m)}. Atidaryk rankiniu būdu.")
                    st["fuel_unfreeze_alerted"] = tiso
                    changed = True
                continue
            st.pop("fuel_frozen", None)
        hist = state.get("_fuel_hist") or {}
        model = recent_weekday_model(hist, d) if hist and config.FUEL_RECENT_WEEKS > 0 else None
        reference = st.get("fuel_last_target") or app_api.opening_prices(mid)
        tgt = rebase_target(m, d, price, today, model) if reference else None
        new = shift_prices(m, reference, tgt) if tgt else None
        if tgt and (new or not st.get("fuel_last_target")):
            st["fuel_last_target"] = tgt if new else reference
        detail = "no move"
        if new:
            ok, detail = app_api.reprice_market(mid, new)
            if not ok:
                log.warning("fuel reprice %s failed: %s", mid, detail)
                if alert:
                    notify.send(f"⚠️ DEGALŲ RINKA: perkainoti nepavyko ({detail[:150]}) — "
                                f"{app_api.question_of(m)}")
        st.update({"fuel_rebased": tiso, "fuel_rebase_price": price,
                   "fuel_rebase_detail": detail, "fuel_rebased_at": now.isoformat()})
        if new:
            st["fuel_rebase_to"] = new
        changed = True
        reports.append({"status": "repriced" if new else "rebased", "market_id": mid,
                        "via": "fuel", "note": f"{_fmt(price)} €/l {tiso}"})
    return reports, changed


def refresh_markets(rows: list[dict], now: datetime, tz: ZoneInfo, state: dict,
                    *, do_resolve: bool) -> tuple[list[dict], bool]:
    """Keep every OPEN daily fuel market on the current model: whenever the
    target from the latest bulletin before its date (re-fitted weekday table,
    a new bulletin) moves >= FUEL_REFRESH_MIN_PP from the bot's last target,
    reprice by that change. The D-1 pause/rebase (rebase_markets) runs first
    and both share the same `fuel_last_target`, so nothing is counted twice."""
    reports, changed = [], False
    if not (do_resolve and config.ARBUS_WRITE_KEY):
        return reports, changed
    hist = state.get("_fuel_hist") or {}
    if not hist:
        return reports, changed
    today = now.astimezone(tz).date()
    for m in rows:
        if app_api.winning_option_of(m) or app_api.status_of(m) != "open":
            continue
        tgt = fuel_target(m)
        if not tgt:
            continue
        fuel, iso = tgt
        d = date.fromisoformat(iso)
        closes = _closes(m)
        if closes is not None and now >= closes:
            continue
        mid = app_api.market_id_of(m)
        st = state.setdefault(mid, {})
        if st.get("fuel_frozen"):
            continue
        days = [k for k, v in hist.items() if v and fuel in v and k < iso and k <= today.isoformat()]
        if not days:
            continue
        base = max(days)
        model = recent_weekday_model(hist, d) if config.FUEL_RECENT_WEEKS > 0 else None
        target = rebase_target(m, d, hist[base][fuel], date.fromisoformat(base), model)
        if not target:
            continue
        reference = st.get("fuel_last_target") or app_api.opening_prices(mid)
        if not reference:
            continue
        new = shift_prices(m, reference, target, config.FUEL_REFRESH_MIN_PP)
        if not new:
            if not st.get("fuel_last_target"):
                st["fuel_last_target"] = reference
                changed = True
            continue
        ok, detail = app_api.reprice_market(mid, new)
        if ok:
            st.update({"fuel_last_target": target, "fuel_refreshed_at": now.isoformat(),
                       "fuel_refresh_base": base})
            reports.append({"status": "repriced", "market_id": mid, "via": "fuel-refresh",
                            "note": f"bazė {base} {_fmt(hist[base][fuel])} €/l"})
            log.info("fuel %s: repriced to the current model (base %s)", mid, base)
        else:
            log.warning("fuel refresh %s failed: %s", mid, detail)
        changed = True
    return reports, changed
