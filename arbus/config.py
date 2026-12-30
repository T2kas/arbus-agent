"""Central configuration for the Arbus market generator."""

from __future__ import annotations

import os
import re
from pathlib import Path


def _clean_env_value(value: str) -> str:
    """Strip an inline `# comment` and surrounding quotes from a .env value.

    Without this, a line like `ANTHROPIC_AICHECK_MODEL=claude-sonnet-5  # cheaper`
    sets the value to "claude-sonnet-5  # cheaper" — a garbage model name that
    the API rejects with a 404. An inline comment is any `#` preceded by
    whitespace; a `#` inside a quoted value or with no space before it (e.g. a
    URL fragment) is kept.
    """
    value = value.strip()
    if value and value[0] not in ("'", '"'):
        value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    return value


def _load_dotenv() -> None:
    """Minimal .env loader (repo root); real env vars always win."""
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            value = _clean_env_value(value)
            if value:
                os.environ.setdefault(key.strip(), value)


_load_dotenv()

def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "on", "true", "yes")


def _env_int(name: str, default: int) -> int:
    """int() from the env, but an unset OR EMPTY OR unparseable value → default.

    GitHub Actions passes an undefined `${{ vars.X }}` as an empty string, which
    would make a bare int(os.environ[...]) crash at import. This keeps a missing
    repo variable harmless."""
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return float(raw)
    except ValueError:
        return default


def _env_str(name: str, default: str) -> str:
    """A string env var, but an unset OR EMPTY value → default.

    GitHub Actions passes an undefined `${{ vars.X }}` as an EMPTY string, so a
    bare os.environ.get(name, default) returns "" instead of the default and a
    model id ends up blank — which made OpenAI's /v1/responses answer 404 for
    every call. This keeps a missing repo Variable harmless."""
    return os.environ.get(name, "").strip() or default


# Generation model. Sonnet by default: a full Opus batch with adaptive thinking
# and many searches per chunk burned ~$5, and with the same web search and
# deterministic gates around it Sonnet loses very little. Easy toggle to compare:
#   ARBUS_OPUS=on   -> generate with Opus 5 (sharper, pricier)
#   ARBUS_OPUS=off  -> Sonnet 5 (default, cheaper)
# An explicit ANTHROPIC_MODEL always wins over the toggle.
MODEL = os.environ.get("ANTHROPIC_MODEL") or (
    "claude-opus-5" if _flag("ARBUS_OPUS") else "claude-sonnet-5")
# Verification is the one stage where judgement pays for itself. Leave empty to
# reuse MODEL, or set ANTHROPIC_VERIFY_MODEL=claude-opus-5 to spend only there.
VERIFY_MODEL = os.environ.get("ANTHROPIC_VERIFY_MODEL", "")
# The resolution check is the other place where being right is worth paying for,
# and it runs a handful of times a day rather than 12 times a batch: the whole
# difference between Sonnet and Opus here is a few cents against a payout that
# cannot be clawed back. Set ANTHROPIC_AICHECK_MODEL="" to fall back to MODEL.
AICHECK_MODEL = os.environ.get("ANTHROPIC_AICHECK_MODEL", "claude-opus-5")

# Extended thinking is charged as output. "off" removes it entirely; the
# scaffolding around the model already does the reasoning we depend on.
ANTHROPIC_THINKING = os.environ.get("ANTHROPIC_THINKING", "adaptive")
# ...but the resolution check keeps it OFF: with thinking on, Sonnet produced a
# reasoning trace before each of its search round-trips, making a 9-market check
# take ~6 min per market (live-measured). The aicheck prompt already spells out
# the reasoning steps, so "off" is far faster and cheaper with little accuracy
# cost. Set ANTHROPIC_AICHECK_THINKING=adaptive to turn it back on.
AICHECK_THINKING = os.environ.get("ANTHROPIC_AICHECK_THINKING", "off")

# Each web search costs money AND injects fetched pages into the context, so
# these are the biggest single cost lever in the batch.
SEARCH_MAX_USES_DRAFT = 6
SEARCH_MAX_USES_VERIFY = 4

# Drafting must NOT use extended thinking. With thinking on (ANTHROPIC_THINKING=
# adaptive), the model spent the whole output budget "thinking" before emitting
# a single candidate, hit max_tokens, and returned truncated/empty JSON — so a
# chunk drafted 0 candidates, the batch accepted nothing, and the top-up rounds
# re-drafted everything: 20 min and a pile of burned tokens for an empty batch
# (live-measured 2026-09-20). Off, the draft emits candidates straight away.
# Set ANTHROPIC_DRAFT_THINKING=adaptive to turn it back on.
DRAFT_THINKING = os.environ.get("ANTHROPIC_DRAFT_THINKING", "off")
# Output budgets. 8K truncated an 11–15-candidate chunk (each candidate carries
# question + options + probs + rules hint + sources), so give real headroom;
# you are billed for tokens generated, not for the ceiling. Anthropic honours
# these; Perplexity caps output near 8K regardless.
DRAFT_MAX_TOKENS = _env_int("DRAFT_MAX_TOKENS", 16000)
STRUCTURE_MAX_TOKENS = _env_int("STRUCTURE_MAX_TOKENS", 12000)
# A rate limit (429) is transient — back off and retry a drafting chunk instead
# of losing it (and, in a burst, the whole batch). Two retries at 15s, 30s.
DRAFT_RATELIMIT_RETRIES = _env_int("DRAFT_RATELIMIT_RETRIES", 2)
DRAFT_RATELIMIT_BACKOFF = _env_int("DRAFT_RATELIMIT_BACKOFF", 15)

# Localize Anthropic web search to Lithuania. The `country` field rejects "LT"
# with a 400 that aborts the call, but `city`/`region`/`timezone` are free-form
# and Lithuania can use them — and localizing is what makes the tool return
# LRT/Delfi pages instead of US results (the reason resolution missed findable
# M.A.M.A./Eurovision outcomes). Leave COUNTRY empty; a bad code kills the call.
ANTHROPIC_SEARCH_CITY = os.environ.get("ANTHROPIC_SEARCH_CITY", "Vilnius")
ANTHROPIC_SEARCH_REGION = os.environ.get("ANTHROPIC_SEARCH_REGION", "Vilnius")
ANTHROPIC_SEARCH_COUNTRY = os.environ.get("ANTHROPIC_SEARCH_COUNTRY", "")
ANTHROPIC_SEARCH_TIMEZONE = "Europe/Vilnius"

# ── RSS sources ─────────────────────────────────────────────────────────────
# Harvest is resilient: a dead feed is logged and skipped, never fatal.
# Add/remove freely — more niche sources (sports, showbiz) improve batch variety.
FEEDS: list[dict] = [
    {"name": "LRT",          "url": "https://www.lrt.lt/?rss"},
    {"name": "LRT Sportas",  "url": "https://www.lrt.lt/naujienos/sportas?rss"},
    {"name": "15min",        "url": "https://www.15min.lt/rss"},
    {"name": "15min Sportas","url": "https://www.15min.lt/rss/sportas"},
    {"name": "Delfi",        "url": "https://www.delfi.lt/rss/feeds/daily.xml"},
    {"name": "Delfi Sportas","url": "https://www.delfi.lt/rss/feeds/sportas.xml"},
    {"name": "Lrytas",       "url": "https://www.lrytas.lt/rss"},
    {"name": "VZ",           "url": "https://www.vz.lt/rss"},
    # TV3: both /rss and /rss/naujienos return an HTML page, not a feed
    # ("not well-formed (invalid token)"), so there is nothing to parse.
    # Its stories still reach us through Google News LT below.
    # Economy / business / geopolitics — the informative side of the batch.
    {"name": "LRT Verslas",  "url": "https://www.lrt.lt/naujienos/verslas?rss"},
    {"name": "15min Verslas","url": "https://www.15min.lt/rss/verslas"},
    {"name": "Delfi Verslas","url": "https://www.delfi.lt/rss/feeds/verslas.xml"},
    {"name": "LRT Pasaulis", "url": "https://www.lrt.lt/naujienos/pasaulyje?rss"},
    # Aggregated top stories — catches what several outlets converge on.
    {"name": "Google News LT",
     "url": "https://news.google.com/rss?hl=lt&gl=LT&ceid=LT:lt"},
]

# Two weeks, sampled evenly per day (see harvest.harvest) — markets should come
# from the period's biggest stories, not just whatever ran yesterday. Within a
# day, stories covered by several outlets rank first: multi-outlet coverage is
# the one engagement signal RSS actually carries.
HARVEST_DAYS = 14
HARVEST_MAX_HEADLINES = 160

# ── PULSE: live social / attention signal (stage 1b) ────────────────────────
# News RSS shows what newsrooms published; the pulse shows what Lithuanians are
# actually searching, discussing and looking up — the culture/hype layer news
# misses. Each source is resilient (a failure is logged and skipped) and every
# signal carries a checkable attention number for the attention gate. See
# arbus/pulse.py. Turn the whole stage off with PULSE_ENABLED=False.
PULSE_ENABLED = True
PULSE_MAX_PER_SOURCE = 12       # cap signals kept per source (keeps the prompt tight)
# Entertainment charts (YouTube trending, Apple Music) are seasoning, not the
# backbone — keep them from flooding the prompt with view-count bait.
PULSE_ENTERTAINMENT_CAP = 5
GOOGLE_TRENDS_GEO = "LT"        # also used as YouTube regionCode
REDDIT_SUBS = ["lietuva", "Lithuania"]  # lietuva = LT-language, Lithuania = mixed/expat
# TikTok Creative Center (best-effort; may be empty if LT is unsupported there).
TIKTOK_COUNTRY = "LT"           # try "" or a bigger market as a fallback if LT is empty
TIKTOK_PERIOD = 7               # trend window in days: 7, 30 or 120
# Apple's public marketing RSS: key-free, genuinely country-scoped charts.
APPLE_STOREFRONT = "lt"

# Nasdaq Vilnius watchlist — the household names whose share moves can seed
# informative "Ar akcijų kaina viršys X?" markets. Quotes come from Yahoo
# Finance's public chart JSON (key-free; ".VS" = Vilnius). A delisted or
# renamed ticker just yields no signal — per-ticker failures never propagate.
NASDAQ_VILNIUS_TICKERS: list[tuple[str, str]] = [
    ("IGN1L.VS", "Ignitis grupė"),
    ("TEL1L.VS", "Telia Lietuva"),
    ("SAB1L.VS", "Artea bankas"),
    ("APG1L.VS", "Apranga"),
    ("KNF1L.VS", "KN Energies"),
    ("GRG1L.VS", "Grigeo"),
    ("NTU1L.VS", "Novaturas"),
    ("AKO1L.VS", "AKOLA Group"),
]

# Optional keyed sources — inert until the key is set, so enabling them is safe.
#   YOUTUBE_API_KEY  free from Google Cloud (YouTube Data API v3) -> Trending LT.
# Spotify Top 50 Lietuva is a documented future source (client-credentials);
# add a _spotify() fetcher to pulse.SOURCES when you wire a key.

# ── Batch shape ─────────────────────────────────────────────────────────────
# 15 by default: the team wants a smaller, higher-signal batch — fewer, better
# markets over a big pile that includes filler.
DEFAULT_BATCH_SIZE = _env_int("DEFAULT_BATCH_SIZE", 15)

# Drafting is THEMED: each chunk carries a mandatory theme, so the balance is
# enforced structurally in code — the model cannot drift into view-count bait
# when its chunk mandate is state affairs. (label, share, mandate-for-prompt).
# The last theme absorbs rounding remainders.
# Themed quotas apply to the ACCEPTED batch, not just the drafted one. The
# informative themes carry more factual constraints (launch date, already
# decided, sources), so they lose more candidates at validation — without
# top-ups a batch drifts back to whatever survives most easily, which is
# culture. After validation, themes below their target are re-drafted.
TOPUP_ROUNDS = 2          # extra drafting rounds for under-delivered themes
TOPUP_OVERDRAFT = 2.0     # draft this multiple of the deficit (some fail again)
# Hard ceiling on drafting calls per batch. Top-ups cost real money, so a batch
# where every theme keeps failing must not spiral: once this many draft calls
# have been made, the batch finishes with whatever it has.
MAX_DRAFT_CALLS = 12
# Rejections from earlier in the same run are fed back into later chunk prompts
# so the model stops repeating a mistake while the batch is still being drafted.
REJECT_FEEDBACK_LIMIT = 8

# Rebalanced 2026-09-21 per team direction: the batch was almost all politics
# and economics (informative/niche), with little culture/sport. Shares now favour
# fun, mass-recognition culture/sport/internet markets and keep the informative
# themes small and mass-only. (label, share, mandate-for-prompt). Shares sum ~1.
DRAFT_THEMES: list[tuple[str, float, str]] = [
    ("kultūra ir pramogos", 0.28,
     "ONLY culture & entertainment a mass 16-35 Lithuanian audience knows and "
     "argues about: music (new releases, AGATA / Spotify LT #1, concerts, "
     "festivals), TV shows and their winners/eliminations, cinema and box office "
     "('kuris filmas bus žiūrimiausias Lietuvoje?'), well-known celebrities and "
     "their public milestones (relationships, projects, records), awards (MAMA, "
     "Eurovision LT), viral cultural moments. FUN and emotional over informative. "
     "Prefer QUICK markets resolving within days to a few weeks."),
    ("sportas", 0.20,
     "ONLY Lithuanian sport with mass appeal: Žalgiris / Rytas in the Euroleague "
     "and LKL, the national teams, LT athletes in the NBA and abroad, single "
     "matches ('ar laimės?', 'kas laimės rungtynes?', 'ar pateks į kitą etapą?'). "
     "Concrete, checkable outcomes — NEVER metaphors like 'atsities' or 'sužibės'."),
    ("influenceriai ir internetas", 0.18,
     "ONLY the biggest Lithuanian creators and internet moments a mass young "
     "audience recognizes: top TikTok / YouTube / Instagram creators, their new "
     "projects, feuds, collaborations and milestones (look up and state the "
     "CURRENT follower/view number first), viral videos, memes, popular games. "
     "No niche accounts. Include 1-2 playful, absurd-angle markets on FAMILIAR "
     "subjects — the kind Polymarket runs, but clearly Lithuanian."),
    ("kasdienybė ir ekonomika", 0.17,
     "ONLY simple everyday-life and everyday-money topics a normal person "
     "understands in ONE reading: fuel / electricity / food prices, minimum wage, "
     "mortgage rates / Euribor, weather extremes and seasons, holidays and events, "
     "public transport, city life, prices of familiar things. AVOID niche macro "
     "indicators and technical finance (no BVP, no bond yields, no obscure "
     "statistics)."),
    ("valstybė ir aktualijos", 0.17,
     "ONLY the BIG, widely-followed state / geopolitics stories the whole country "
     "is talking about: elections and party ratings, a major Seimas or "
     "presidential decision in the news, Ukraine-war and airspace-security "
     "milestones that affect Lithuania. Keep it to a FEW; skip niche legislative "
     "detail. Prefer concise statement-style headlines."),
]

# App goes live ~mid-September 2026. Per team direction, generate markets that
# resolve from 2026-08-10 onward (no market may resolve earlier than this).
# Set to "" once live (then only "must be in the future" applies).
MIN_RESOLVE_DATE = "2026-08-10"
# Duration mix targets (informational — enforced softly via prompt + report)
DURATION_MIX = {"short": 0.30, "medium": 0.50, "long": 0.20}
# Boundaries in days used to (re)classify duration from resolve_by
SHORT_MAX_DAYS = 2
MEDIUM_MAX_DAYS = 30

# ── Gambling-language linter ────────────────────────────────────────────────
# Stems matched case-insensitively inside user-facing Lithuanian text.
# NOTE: the bare word "bet" is deliberately absent — in Lithuanian it means
# "but" and is one of the most common conjunctions in the language.
BANNED_STEMS = [
    "lažyb",        # lažybos, lažybų ...
    "lažin",        # lažintis, lažinuosi ...
    r"\bstatym",    # statymas as its own word — NOT įstatymas (law) / pastatymas
    "koeficient",   # koeficientas (odds)
    "kazino",
    "azart",        # azartiniai lošimai
    "lošim",        # lošimas, lošimai
    "bukmeker",
    "totalizator",
    "jackpot",
    "wager",
    "odds",
]

# ── Blocked subjects (editorial taste, curated by the team) ─────────────────
# Case-insensitive substrings. Markets whose question mentions any of these
# are rejected, and the generator is told upfront to avoid them. Add niche
# creators or dead-end angles here as you spot them in batches.
BLOCKED_SUBJECTS = [
    "šeškės",                 # niche creator group, not mass-audience
    "statybų transliacij",    # stadium-livestream-metrics angle: about nothing
]

# ── Headline-clarity linter ─────────────────────────────────────────────────
# Vague phrasing that must never appear in the QUESTION text (rigor belongs
# in the resolution criteria, the headline must be instantly clear).
VAGUE_STEMS = [
    "panaš",            # panašaus lygio, panašiai ...
    "artimiaus",        # artimiausią savaitę / artimiausiu metu
    "netrukus",
    "greitu metu",
    "pvz",              # examples belong in the rules, not the headline
    "ir pan",
    "ir kt",
    "ar kitok",         # "ar kitoks sprendimas" style catch-alls
    # "any member of an undefined class" — resolution nightmare unless the
    # class is objectively defined (precise measurable phrases like
    # "bent vieną dieną 30 °C" are fine and don't match these stems)
    "bent vienoje didž",
    "bent vienas didel",
    "bent viena didel",
    "bent vienas stambus",
    "bent viena stambi",
    "bent vienas žinomas",
    "bent viena žinoma",
    "bent vienas populiarus",
    "kardinaliai",      # "kardinaliai pakeistą įvaizdį" — unmeasurable intensifier
    "įvaizd",           # "išlaikys įvaizdį" — a person's "image" is not checkable
    "emocing",          # "emocinga reakcija" — mood, not a verifiable event
    # Sports-page metaphors — no source ever reports that a team "bounced
    # back"; ask for the concrete outcome ("pateks į kitą etapą") instead.
    "atsities",
    "atsigaus",
    "sužibės", "suzibes",
    "nustebins",
]

# ── Low-value "market just to be a market" patterns ─────────────────────────
# Team direction 2026-09-22: the batch had too many chart-tracking music markets
# "about nothing" and too many niche single-athlete stat props. Reject both.
#
# 1) CHART-POSITION PERSISTENCE — asking whether the ALREADY-KNOWN leader stays
#    on top ("ar „X" išliks #1 / top 10", "iki kada išsilaikys #1"). The winner
#    is already known, so there is no real question. Matches a persistence verb
#    (išlieka / išsilaiko / liks / išsilaikys) near a rank word (#1 / top / pirm
#    / vieta). NOTE: "kas bus #1?" (who WILL be #1) has no persistence verb and
#    stays legal — genuine uncertainty.
# A persistence VERB (stays / holds on / doesn't drop) co-occurring with a RANK
# token (#1 / top N / first place) means "will the current leader stay on top" —
# the answer is already known. Checked as co-occurrence (both present), which is
# robust to word order and Lithuanian inflection without a brittle gap regex.
CHART_PERSIST_VERB_RE = re.compile(
    r"išlie|islie|išlik|islik|išsilaik|issilaik|nenukris|nekris|"
    r"\bliks\b|\blieka\b|\blaikysis\b|\bilaikys\b", re.IGNORECASE)
CHART_RANK_RE = re.compile(
    r"#\s*\d|\btop\s*\d|\bnr\.?\s*\d|pirmoj|pirmame|pirma\w*\s+viet|pirmoje\s+viet",
    re.IGNORECASE)
# 2) SINGLE-ATHLETE MICRO-STAT PROP — one player's box-score line ("ar X surinks
#    dviženklį", "ar X padarys dublį dublį", double-double / triple-double). Too
#    niche for a mass market.
ATHLETE_STATLINE_RE = re.compile(
    r"dviženkl|dvizenkl|dublis\s+dublis|dubl[įiı]\s+dubl|dvigub\w*\s+dubl|"
    r"trigub\w*\s+dubl|double.?double|triple.?double",
    re.IGNORECASE)

# ── Open-ended binary questions need a time anchor ──────────────────────────
# "Ar rinktinė paskelbs galutinį sąrašą?" WILL eventually happen — without a
# time bound the question is meaningless. A binary headline must contain either
# a coarse time reference or an event scope (the event then defines timing).
TIME_HINT_STEMS = [
    "sausio", "sausį", "sausi", "vasario", "vasarį", "vasari", "kovo", "kovą",
    "balandžio", "balandi", "balandį", "gegužės", "geguzes", "gegužę",
    "birželio", "birzelio", "birželį", "liepos", "liepą", "liepa",
    "rugpjūčio", "rugpjucio", "rugpjūtį", "rugsėjo", "rugsejo", "rugsėjį",
    "spalio", "spalį", "spali", "lapkričio", "lapkricio", "lapkritį",
    "gruodžio", "gruodzio", "gruodį",
    "šiemet", "siemet", "vasarą", "vasara", "rudenį", "rudeni", "ruden",
    "žiemą", "ziema", "pavasarį", "pavasari", "sezon", "iki 20", "per 20",
    # Relative windows are time bounds too — "per mėnesį", "pirmą rodymo
    # savaitgalį", "per 30 dienų", "ketvirtį", "metų pabaigoje".
    "savaitgal", "savait", "mėnes", "menes", "ketvirt", "dienų", "dienu",
    # Stems, not full forms: "pabaigos"/"pabaigoje", "pradžios"/"pradžioje".
    "per parą", "pabaig", "pradži", "pradzi", "metų gale", "metu gale",
]

# A bare year is a time bound too — "Ar ES 2026 m. priims sankcijų paketą?" is
# bounded, and rejecting it cost 11 good markets in one batch. Matched
# separately from the stem list because a substring like "20" would fire on
# thresholds ("20 tūkst.") and dates inside entity names.
TIME_HINT_RE = re.compile(r"\b20\d{2}\b")
EVENT_SCOPE_STEMS = [
    "rungtyn", "final", "čempionat", "cempionat", "turnyr", "lyg", "etap",
    "rinkim", "festival", "koncert", "apdovanojim", "olimp", "grand prix",
    "švent", "svent", "atrank", "varžyb", "varzyb", "eurovizij", "pusfinal",
    "ture", "tour",
]

# ── Headline-format linter ──────────────────────────────────────────────────
# Detail that belongs in the RESOLUTION RULES must never clutter the QUESTION.
# Parentheses are banned outright (parenthetical caveats go in the rules), and
# these words are rules-only noise in a headline:
#   "viešai" (publicly) — once a market resolves on an announcement it is public
#   by definition; say "must be a public statement" in the rules instead.
# Matched as stems (viešai, viešas; oficialiai, oficialus, oficialų...).
#   "viešai"   — anything announced is public by definition
#   "oficial*" — if a market resolves at all, it resolves on official facts;
#                where "official" is defined belongs in the rules
HEADLINE_NOISE_WORDS = ["viešai", "viešas", "oficial"]

# Causal / speculative links cannot be verified: no source ever reports that
# event A "encouraged" or "caused" event B. Predict the second event directly.
# Kills: "Ar „Mere" uždarymas paskatins kito tinklo atėjimą?"
CAUSAL_RE = re.compile(
    r"\b(paskatins|paskatino|paskatintų|lems|nulems|nulemtų|sąlygos|sąlygotų"
    r"|turės\s+įtakos|padarys\s+įtaką|dėl\s+to\s+bus)\b",
    re.IGNORECASE,
)

# ── Unresolvable-option / subjective-premise linter ─────────────────────────
# Multi-outcome options must be concrete, mutually exclusive, publicly
# checkable outcomes. These stems mark options that instead describe intent,
# tempo, tone, or degrees of ambiguity — you cannot verify "kept it slow" or
# "quietly shelved" against any source, so the market can never resolve.
# Matched case-insensitively inside OPTION text. Archetype this kills: a market
# whose options were "actively push the impeachment" / "keep it on the slow
# track" / "quietly put it in a drawer" — moods, not outcomes.
SUBJECTIVE_OPTION_STEMS = [
    "ant lėto",
    "į stalčių",
    "i stalčių",
    "be aiškaus",
    "be aiškių",
    "be aktyvi",         # "be aktyvių veiksmų"
    "faktiškai",
    "de facto",
    "neoficial",         # neoficialiai
    "tyliai",
    "aktyviai stum",     # aktyviai stumti
    "palikti kaip yra",
    "padėta į stal",
    "padeta i stal",
    "pusiau",            # "pusiau paremti" and similar half-measures
    "ant stabdž",        # "nuleisti ant stabdžių" — colloquial, unverifiable
    "po kilimu",         # "nušluoti po kilimu"
    "numarin",           # "numarinti tylomis"
    "įšaldy", "išaldy", "užšaldy", "uzsaldy",  # "įšaldyti klausimą"
]

# Undefined-superlative framings: "the main / primary <decision / stance /
# message / signal / reaction>" — who decides which is 'the main' one is itself
# subjective, so the market is unresolvable. Match a "pagrindin*" superlative
# close to a subjective-stance noun in the QUESTION. Kept narrow (proximity +
# specific nouns) so legit uses like "pagrindinis prizas/favoritas" are safe.
MAIN_STANCE_RE = re.compile(
    r"pagrindin\w*(?:\W+\w+){0,6}?\W+"
    r"(sprendim|pozicij|nuostat|žinut|zinut|signal|reakcij|krypt|žingsn|zingsn|akcent|turin)",
    re.IGNORECASE,
)

# Data-source attribution belongs in the resolution rules, not the QUESTION.
# "pagal X duomenis / kainoraštį / rodiklį" in a headline is noise — Polymarket
# keeps the source of truth in the rules and the sources list, and the headline
# just states the idea. Match "pagal ... <source-word>" in the question.
SOURCE_ATTR_RE = re.compile(
    r"pagal\b(?:\W+\w+){0,6}?\W+"
    r"(duomen|kainoraš|rodikl|skelbiam|tarnyb|skaičiav|skaiciav|apskaič|vertinim|statistik|ataskait)",
    re.IGNORECASE,
)

# Day-precision dates do not belong in a headline. The resolve_by field and the
# rules carry exact timing; the headline may reference a MONTH or a season
# ("rugpjūčio mėnesį", "šį rudenį") or nothing at all. This is the difference
# between the bloated
#   "Ar Vilniuje bent vieną dieną tarp 2026 m. rugpjūčio 1–31 d. oficialiai bus
#    užfiksuotas ≥30 mm paros kritulių kiekis pagal LHMT duomenis?"
# and the clean
#   "Ar Vilniuje rugpjūčio mėnesį bus užfiksuotas ≥30 mm paros kritulių kiekis?"
_LT_MONTHS = ("sausio|vasario|kovo|balandžio|gegužės|birželio|liepos|"
              "rugpjūčio|rugsėjo|spalio|lapkričio|gruodžio")
HEADLINE_DATE_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}"                                   # 2026-08-15
    rf"|(?:{_LT_MONTHS})\s+\d{{1,2}}\s*(?:[–—-]\s*\d{{1,2}}\s*)?d\."  # rugpjūčio 15 d.
    r"|\b\d{1,2}\s*d\.\s*(?:mėn\.)?\s*\d{4}",              # 15 d. 2026
    re.IGNORECASE,
)

# ── Categories ──────────────────────────────────────────────────────────────
# Free-text categories produced labels like "Ekonomika & finansai (atlyginimai,
# valstybės statistika)", which makes reports and any app-side filtering
# useless. Model output is normalized to this fixed set (first keyword match
# wins; anything unmatched becomes "kita").
CATEGORIES: dict[str, list[str]] = {
    "geopolitika":  ["geopolit", "karas", "ukrain", "rusij", "nato", "saugum",
                     "gynyb", "dron", "oro erdv", "sankcij", "baltarus"],
    "politika":     ["politik", "seim", "prezident", "vyriausyb", "rinkim",
                     "partij", "įstatym", "svietim", "švietim", "education"],
    "ekonomika":    ["ekonom", "finans", "kain", "infliac", "atlyginim", "mokes",
                     "palūkan", "palukan", "bvp", "skol", "nedarb", "biudzet",
                     "biudžet", "economy", "economics", "demograf", "gyventoj"],
    "verslas":      ["versl", "įmon", "imon", "akcij", "birž", "birz", "bank",
                     "company", "business", "stock"],
    "sportas":      ["sport", "krepšin", "krepsin", "futbol", "žalgir", "zalgir",
                     "rytas", "olimp", "rinktin"],
    "kultura":      ["kultur", "kultūr", "muzik", "kin", "film", "festival",
                     "renginy", "rengin", "tv", "culture"],
    "influenceriai": ["influenc", "kūrėj", "kurej", "tiktok", "youtub",
                      "instagram", "socialini"],
    "orai":         ["ora", "weather", "karšt", "karst", "temperat", "lhmt"],
}
DEFAULT_CATEGORY = "kita"

# ── Dedupe ──────────────────────────────────────────────────────────────────
DEDUPE_SIMILARITY = 87        # rapidfuzz token_set_ratio threshold (0-100)
DEDUPE_LOOKBACK_DAYS = 60     # compare against markets created in this window

# ── Verification ────────────────────────────────────────────────────────────
# Candidates per verification call. Bigger chunks = fewer calls, and the system
# prompt + tool setup is paid once per call rather than per candidate.
VERIFY_CHUNK_SIZE = 12
# Z.AI (Zhipu) GLM — OpenAI-compatible endpoint. Unlike Perplexity it is NOT
# search-native, so research/verification depend on the server-side web_search
# tool below; without it GLM answers from memory and verification degrades.
ZAI_BASE_URL = "https://api.z.ai/api/paas/v4/chat/completions"
ZAI_MODEL = "glm-4.6"
ZAI_STRUCTURE_MODEL = "glm-4.6"
ZAI_WEB_SEARCH = True
# GLM is verbose and truncated a 15-candidate batch at 8K, producing JSON that
# ends mid-object. Give the structuring step room; the floor applies only to
# this provider.
ZAI_STRUCTURE_MIN_TOKENS = 20000
# GLM also drifts from the schema on long batches, so it drafts in smaller
# chunks than the search-native providers.
ZAI_DRAFT_CHUNK_SIZE = 8

PERPLEXITY_MODEL = _env_str("PERPLEXITY_MODEL", "sonar-pro")  # draft + verify
# sonar-pro for structuring too: the small "sonar" model corrupts Lithuanian
# diacritics when copying text (tested 2026-07-13).
PERPLEXITY_STRUCTURE_MODEL = "sonar-pro"
# NOTE (tested 2026-07-28): for RESOLUTION, Anthropic web search beats
# Perplexity decisively — side by side, Opus found the exact LRT article, score
# and return-leg date for a Žalgiris tie while Perplexity (even
# sonar-reasoning-pro) returned "nerasta" for the same market and for Eurovision.
# The differentiator is the SEARCH BACKEND, not the model: Anthropic's
# web_search, localized to Vilnius, surfaces LRT/Delfi; Perplexity's does not.
# So prefer LLM_PROVIDER_AICHECK=anthropic. The sweet spot is Sonnet 5, which
# uses the SAME Anthropic search as Opus at about half the cost; Opus only for
# maximum reasoning on ambiguous cases. This Perplexity model applies only if
# you still route the check through Perplexity.
PERPLEXITY_AICHECK_MODEL = _env_str(
    "PERPLEXITY_AICHECK_MODEL", "sonar-reasoning-pro")

# ── OpenRouter: one key → OpenAI / DeepSeek / Gemini / … + web search ────────
# An OpenAI-compatible gateway for trying cheaper reasoning models than Opus.
# Web search (Exa) is added by appending ":online" to the model id, so any model
# can ground answers in current sources. Pick a model per stage by its id.
#   Resolution (reasoning matters): openai/gpt-5 (default), openai/o4-mini,
#     deepseek/deepseek-r1 (cheapest reasoning), google/gemini-2.5-pro.
#   Search engine: "exa" ($0.005/search) or "parallel" ($0.001, cheapest).
OPENROUTER_MODEL = _env_str("OPENROUTER_MODEL", "openai/gpt-5")
OPENROUTER_AICHECK_MODEL = _env_str("OPENROUTER_AICHECK_MODEL", "openai/gpt-5")
OPENROUTER_STRUCTURE_MODEL = _env_str(
    "OPENROUTER_STRUCTURE_MODEL", "openai/gpt-5")
OPENROUTER_SEARCH_ENGINE = os.environ.get("OPENROUTER_SEARCH_ENGINE", "exa")
OPENROUTER_SEARCH_RESULTS = int(os.environ.get("OPENROUTER_SEARCH_RESULTS", "5"))

# ── OpenAI (native key, Responses API + built-in web search) ─────────────────
# Direct OpenAI, for testing GPT-5 / o-series on their own credits. Swap the
# model to compare: gpt-5 (default), gpt-5-mini (cheaper), o4-mini (reasoning).
# OpenAI's web search accepts a Lithuania country code, so it is localized here.
OPENAI_MODEL = _env_str("OPENAI_MODEL", "gpt-5")
OPENAI_AICHECK_MODEL = _env_str("OPENAI_AICHECK_MODEL", "gpt-5")
OPENAI_STRUCTURE_MODEL = _env_str("OPENAI_STRUCTURE_MODEL", "gpt-5")
OPENAI_SEARCH_COUNTRY = _env_str("OPENAI_SEARCH_COUNTRY", "LT")
# Reasoning models spend output budget thinking; floor the visible-answer room
# generously, or GPT-5 can burn the whole budget reasoning and return an empty
# message (the weather market came back <no output>). Unused tokens are not
# billed, so a high cap is free insurance.
OPENAI_MIN_OUTPUT_TOKENS = int(os.environ.get("OPENAI_MIN_OUTPUT_TOKENS", "8000"))
# Reasoning effort for GPT-5 / o-series: "minimal" | "low" | "medium" | "high".
# Default "low" — GPT-5's default effort billed ~1 EUR for one check; low keeps
# the wrong-year/namesake reasoning at a fraction of the cost. "" omits it.
OPENAI_REASONING_EFFORT = os.environ.get("OPENAI_REASONING_EFFORT", "low")
# Force GPT-5 to actually USE web search. With "auto" (the API default) GPT-5,
# given a large headlines/pulse context, often answered without searching, so
# the batch was grounded only on what we fed it and searches read 0. "required"
# makes it call the web_search tool. Set OPENAI_TOOL_CHOICE=auto to relax it.
OPENAI_TOOL_CHOICE = _env_str("OPENAI_TOOL_CHOICE", "required")

# Draft in chunks: Perplexity output caps around 8K tokens, so one call can't
# reliably carry 35 candidates through draft + structure.
DRAFT_CHUNK_SIZE = 15

# ── Resolution system (see Notion "Resolution logika", v1) ──────────────────
# Arbus runs an AMM and takes the other side of user bets, so a slow resolution
# is a leak: whoever already knows the outcome can keep trading against a stale
# price. Freezing is therefore immediate and cheap, and every later step is
# deliberate.
#
# Economy (Arbucks). Start balance 250, max bet 10 000, 1 EUR ~ 400 Arbucks.
# Bonds are deliberately large relative to the start balance so that being
# wrong hurts a new user rather than costing something they do not miss.
PROPOSAL_BOND_STANDARD = 200
PROPOSAL_BOND_IMPORTANT = 450
# Polymarket's dispute bond equals the proposer's bond, and for good reason: a
# challenger risking more than the proposer needs to be far more certain than
# the proposer was, so nobody disputes and false reports go unchallenged. Ours
# mirrors the bond of the request being challenged — 200 against a standard
# report, 450 against an important one. CHALLENGE_BOND is only the fallback
# when the original bond cannot be read.
CHALLENGE_BOND = PROPOSAL_BOND_STANDARD
REWARD_CORRECT_PROPOSAL = 30
CHALLENGE_REWARD_SHARE = 0.50      # of the proposal bond, to a correct challenger
ELIGIBILITY_MIN_PREDICTIONS = 5    # before a user may propose a resolution
                                   # (start low, raise once reporting works)
CHALLENGE_WINDOW_HOURS = 2

# Circuit breaker. A price move alone is not evidence of leaked information —
# one whale simply predicting hard would trip it — so a move only counts when
# several distinct users move the same way inside the window. All three are
# env-tunable so the threshold can change without a code edit (and `arbus watch`
# prints them each run, so the active setting is never a guess).
CB_WINDOW_MINUTES = _env_int("CB_WINDOW_MINUTES", 10)
CB_PRICE_MOVE = _env_float("CB_PRICE_MOVE", 0.20)               # 20 pct points
CB_MIN_DISTINCT_USERS = _env_int("CB_MIN_DISTINCT_USERS", 3)

# Stricter breaker for a market a user has PROPOSED a result for. Such a market
# is close to resolving, so leaked information is more likely and cheaper to act
# on — we watch a longer window for a smaller move. These apply only while the
# proposal is live and the market is still open (once it closes, the breaker
# can't touch it anyway). Reading proposals needs ARBUS_WRITE_KEY (service_role);
# without it every market just uses the default thresholds above.
CB_PROPOSED_WINDOW_MINUTES = _env_int("CB_PROPOSED_WINDOW_MINUTES", 30)
CB_PROPOSED_PRICE_MOVE = _env_float("CB_PROPOSED_PRICE_MOVE", 0.10)   # 10 pct points
CB_PROPOSED_MIN_DISTINCT_USERS = _env_int("CB_PROPOSED_MIN_DISTINCT_USERS", 3)

# Admin presses resolve in the app dashboard; settlement waits this long so a
# misclick can be undone. Payouts cannot be clawed back once made.
SETTLEMENT_DELAY_MINUTES = 5

# Markets whose resolve_by has passed but which nobody reported would otherwise
# sit open forever. This is an ADDITION to the two paths in the Notion spec —
# set to 0 to disable it and rely only on the circuit breaker and user reports.
DEADLINE_SWEEP_GRACE_DAYS = 1

# Search budget = the main lever for BOTH cost and latency. Each web search is a
# separate server-side round-trip (Anthropic emits a `pause_turn` and we make
# another streaming call per search), so on a slow tier 5 searches meant ~5-6
# sequential calls and minutes per market — live-measured. Two tiers: when a
# resolver already handed us the deciding number (a stock price, a temperature)
# the model only has to read it, so a couple of searches suffice; when nobody
# cited a source and there is no feed (M.A.M.A., Eurovision) it has to FIND the
# outcome. `_run` picks the tier from whether facts were injected. All are
# env-tunable — raise for thoroughness on hard events, lower for speed.
#
# FACT tier = 0: when a resolver already fetched the deciding number (Ignitis
# price, Vilnius temperature, diesel price) the model must READ it, not search.
# Live, it was searching anyway despite the injected fact, burning credits AND
# the shared web_search rate limit — which then rate-limited the LATER markets in
# the same run. 0 searches (no search tool at all) makes a fact market answer
# straight from the feed: ~0.02 EUR, no rate-limit, no cascade. Bump to 1 only if
# a fact ever needs a confirming search.
#
# OPEN tier: 3 was measured too tight — a search-heavy market (Eurovision) wanted
# a 4th search, hit the per-turn cap, and _research_with_search_retry re-ran the
# whole sequence after a 20s wait (~5 min). A single 4-search pass is faster and
# cheaper, and the cap-hit retry below bumps the budget instead of wasting a turn.
AICHECK_MAX_SEARCHES = int(os.environ.get("AICHECK_MAX_SEARCHES", "0"))
AICHECK_MAX_SEARCHES_OPEN = int(os.environ.get("AICHECK_MAX_SEARCHES_OPEN", "4"))
# A user PROPOSAL (and its dispute) decides a real payout, so the check must not
# just read the cited link — it searches independently and cross-checks several
# sources, treating any cited source as a hint. Worth the extra searches.
AICHECK_PROPOSAL_SEARCHES = int(os.environ.get("AICHECK_PROPOSAL_SEARCHES", "5"))
# Output budget for the aicheck call. Anthropic silently returns whatever it
# generated when this is hit mid-answer (only a log warning, no error), so a too-
# tight cap truncates the response before its SIŪLOMA BAIGTIS line — which then
# triggered a full retry that RE-RAN every web search, paying for them twice.
# You are billed for tokens the model actually generates, NOT for this cap, so a
# generous ceiling is essentially free: a short verdict still costs ~300 tokens,
# the cap only lets the model reach the end of it after its inline reasoning
# across several searches. Set high enough that truncation (and the wasteful
# re-search retry) effectively never happens; it stays well under Sonnet's
# per-response maximum.
AICHECK_MAX_TOKENS = int(os.environ.get("AICHECK_MAX_TOKENS", "16000"))
# The web-search tool gets rate-limited when many markets run in a burst (the
# request returns 200 but the model reports "limit exceeded" and finds nothing).
# Retry that single market after a backoff (also covers a truncated response),
# and pace the checks so it is rarer.
AICHECK_SEARCH_RETRIES = 1
# 20s did not reliably clear Anthropic's web_search rate limit (it is a rolling
# per-minute window), so a retry hit the same wall. 40s clears it. Rare now that
# fact markets do 0 searches — most of the search load (and the cascade that
# rate-limited later markets in a run) is gone.
AICHECK_SEARCH_BACKOFF_SECONDS = 40
# Hard wall-clock bound per check. A market whose event has not resolved yet
# (a live Conference League qualifier, live-measured) searches all the way to
# its budget and still lands on "dar neaišku" — the right verdict, but it took
# ~10 min to reach it and would stall a 9-market batch. Anthropic's keep-alive
# pings defeat an httpx read timeout and Windows has no signal.alarm, so the
# check runs on a daemon thread we stop waiting on after this many seconds and
# return the same honest unknown. Generous enough that a resolvable market
# (Eurovision finished in ~2 min) always completes; only the pathological
# unresolved case is cut off. Env-tunable for a faster interactive run.
AICHECK_TIMEOUT_SECONDS = int(os.environ.get("AICHECK_TIMEOUT_SECONDS", "300"))
# Prices for the per-check cost line (Anthropic list prices, USD per 1M tokens;
# search is per request). Rough on purpose — a "3 vs 15 cents" signal, not a
# bill. Defaults are Claude Sonnet 5 + web_search ($10/1000). Override per .env
# if you switch model or Anthropic changes prices.
AICHECK_PRICE_INPUT_PER_M = float(os.environ.get("AICHECK_PRICE_INPUT_PER_M", "3.0"))
AICHECK_PRICE_OUTPUT_PER_M = float(os.environ.get("AICHECK_PRICE_OUTPUT_PER_M", "15.0"))
AICHECK_PRICE_CACHE_READ_PER_M = float(os.environ.get("AICHECK_PRICE_CACHE_READ_PER_M", "0.30"))
AICHECK_PRICE_CACHE_WRITE_PER_M = float(os.environ.get("AICHECK_PRICE_CACHE_WRITE_PER_M", "3.75"))
AICHECK_PRICE_SEARCH = float(os.environ.get("AICHECK_PRICE_SEARCH", "0.01"))
AICHECK_EUR_PER_USD = float(os.environ.get("AICHECK_EUR_PER_USD", "0.92"))
# Perplexity (sonar-reasoning-pro) list prices, USD, so the check cost shows for
# the perplexity provider too (it reports prompt/completion tokens + searches).
PERPLEXITY_PRICE_INPUT_PER_M = float(os.environ.get("PERPLEXITY_PRICE_INPUT_PER_M", "2.0"))
PERPLEXITY_PRICE_OUTPUT_PER_M = float(os.environ.get("PERPLEXITY_PRICE_OUTPUT_PER_M", "8.0"))
PERPLEXITY_PRICE_SEARCH = float(os.environ.get("PERPLEXITY_PRICE_SEARCH", "0.005"))
# OpenAI (GPT-5) list prices, USD per 1M tokens — approximate, for the cost line
# only. Reasoning tokens are billed as output and are already counted in
# output_tokens. Override if you switch model or prices change.
OPENAI_PRICE_INPUT_PER_M = float(os.environ.get("OPENAI_PRICE_INPUT_PER_M", "1.25"))
OPENAI_PRICE_OUTPUT_PER_M = float(os.environ.get("OPENAI_PRICE_OUTPUT_PER_M", "10.0"))

# When a market cites a source, fetching that page ourselves (a free HTTP GET)
# and injecting its text lets the model READ the source instead of paying to
# web-search for it — each search pulls a full page (~5-15k tokens) into the
# input at input-token price, so this is the single biggest cost lever. With a
# real source in hand the model needs at most a confirming search, not a hunt.
AICHECK_SOURCE_FETCH = os.environ.get("AICHECK_SOURCE_FETCH", "on").strip().lower() != "off"
AICHECK_SOURCE_MAX_CHARS = int(os.environ.get("AICHECK_SOURCE_MAX_CHARS", "6000"))
# Data-file sources (a box-office CSV/XLSX, a stats table) carry the answer in
# rows, so they get a larger budget than a prose page.
AICHECK_DATA_MAX_CHARS = int(os.environ.get("AICHECK_DATA_MAX_CHARS", "12000"))
AICHECK_MAX_SEARCHES_WITH_SOURCE = int(os.environ.get("AICHECK_MAX_SEARCHES_WITH_SOURCE", "1"))
# When the failure is the model hitting its per-turn search cap (it wanted MORE
# searches, not a rate limit), a backoff buys nothing — retry immediately with
# this many extra searches so the second turn can actually finish.
AICHECK_SEARCH_CAP_BUMP = int(os.environ.get("AICHECK_SEARCH_CAP_BUMP", "2"))
APP_CHECK_DELAY_SECONDS = 4       # pause between markets to spread search calls
# After the check, fetch every URL the model cited and confirm it actually
# loads. Fabricated links (the model has invented eurovision.tv and nba.com URLs
# that 404) are the clearest hallucination signal there is. A request that fails
# outright is treated as "unknown", never as proof the link is fake — so the
# sandbox, where all outbound calls fail, does not flag real sources.
AICHECK_VERIFY_URLS = True

# Optional keyless JSON feed of average fuel prices (LEA). There is no stable
# public endpoint today; point this at one when the team has it and resolvers.py
# will inject the real diesel/petrol price into fuel-market checks.
FUEL_PRICE_URL = os.environ.get("FUEL_PRICE_URL", "")
# The official LEA daily fuel-price page. No JSON API, so resolvers.py scrapes
# the average diesel/petrol price out of the HTML as a fallback.
FUEL_LEA_URL = os.environ.get(
    "FUEL_LEA_URL", "https://www.ena.lt/degalu-kainos-degalinese/")
# How many recent daily LEA bulletins to walk for the period HIGH — a fuel
# threshold market ("reached X at least once by <date>") needs the running max,
# not just today. ~30 covers the weeks-long windows these markets use; each is
# one free HTTP GET. Raise for a longer window, lower for speed.
FUEL_BULLETIN_LOOKBACK = int(os.environ.get("FUEL_BULLETIN_LOOKBACK", "30"))

# ── No-event fallback: why VOID is not a normal outcome ─────────────────────
# Polymarket and Kalshi settle "the event did not happen" from the market's own
# rules — usually NO — rather than cancelling the market. Cancelling is their
# last resort for a broken market, not their answer to a cancelled concert.
# We copy that: every market's rules must say up front what happens if the
# event is called off, postponed or never announced. If the model forgets, the
# validator appends the default below, so no market can ship without the clause.
FALLBACK_RE = re.compile(
    r"neįvyk|neivyk|atšauk|atsauk|nukel|nepaskelb|nebus paskelb|nesutei", re.I
)
FALLBACK_BINARY = ("Jei įvykis neįvyks, bus atšauktas arba nukeltas vėlesniam "
                   "laikui nei nurodyta data — rinka baigiasi „Ne“.")
FALLBACK_MULTI = ("Jei iki nurodytos datos oficialus rezultatas nebus "
                  "paskelbtas (įvykis atšauktas ar nukeltas), rinka sprendžiama "
                  "pagal pirmą oficialų rezultatą, paskelbtą po tos datos.")

# ── Job 2: resolution monitoring ────────────────────────────────────────────
# Sources publish after the fact, so a market resolving on the 1st may only be
# checkable on the 3rd. Markets become due once their date has passed by this
# many days.
RESOLVE_GRACE_DAYS = 1
RESOLVE_CHUNK_SIZE = 8      # markets per resolution LLM call
# A verdict is applied automatically only at HIGH confidence with a cited
# source; everything else waits for a human. Resolving wrongly takes credits
# from users who earned them, which is much harder to undo than resolving late.
RESOLVE_AUTO_APPLY_CONFIDENCE = "HIGH"

# ── Market images ───────────────────────────────────────────────────────────
# Each market gets a picture from its own source article's og:image tag. See
# arbus/images.py for the rights caveat before showing these to users.
IMAGES_ENABLED = True
IMAGE_MAX_SOURCES = 3     # stop after this many source URLs per candidate
IMAGE_TIMEOUT = 12

# ── Publishing to the Arbus app ─────────────────────────────────────────────
# Set ARBUS_API_URL + ARBUS_API_KEY in .env once the app endpoint exists.
# `python -m arbus publish --dry-run` prints the payload without sending.
ARBUS_API_URL = os.environ.get("ARBUS_API_URL", "")
ARBUS_API_KEY = os.environ.get("ARBUS_API_KEY", "")
# Separate key for the ONE write the bot makes — freezing a market
# (`arbus watch --freeze`). Reads use the public anon ARBUS_API_KEY; freezing
# needs a privileged (service_role) key that row-level security accepts. Keep it
# distinct so the anon key can stay public and only this one power is gated. If
# unset, freezing falls back to ARBUS_API_KEY (works if that is itself a
# service key). Provide it as a secret; never commit it.
ARBUS_WRITE_KEY = os.environ.get("ARBUS_WRITE_KEY", "")
ARBUS_API_TIMEOUT = 30
# Read the app's live markets before drafting, so the generator never proposes
# something users can already see. Skipped silently when the app is unreachable.
APP_DEDUPE = True
# Which market statuses in the APP mean "trading is stopped, an admin has to
# decide". The app owns these strings, so the list is generous on purpose and
# matched case-insensitively; `python -m arbus app --schema` shows the real
# values in use.
APP_FROZEN_STATUSES = {
    # paused / pristabdyta
    "paused", "pause", "pristabdyta", "pristabdytas", "suspended", "halted",
    # stopped / sustabdyta — trading ended, outcome not paid yet
    "stopped", "stop", "sustabdyta", "sustabdytas", "closed", "close",
    "ended", "finished", "locked", "trading_closed", "expired", "baigta",
    # explicitly waiting for a decision
    "frozen", "uzsaldyta", "užšaldyta", "pending", "pending_resolution",
    "awaiting_resolution", "resolving",
}
# ...but never re-check a market that is already settled. "closed" above is
# deliberately broad, and without this a resolved market would be checked (and
# paid for) on every run.
APP_SETTLED_STATUSES = {
    "resolved", "settled", "paid", "paid_out", "issprestas", "išspręstas",
    "cancelled", "canceled", "void", "atsaukta", "atšaukta", "archived",
}

# ── Paths (relative to repo root) ───────────────────────────────────────────
DB_PATH = "data/arbus.db"
REPORT_DIR = "reports"
EXPORT_DIR = "exports"


# Also check markets whose resolution date has passed while they are still
# trading. Nobody pauses those, so nothing would ever look at them — and under
# an AMM a known outcome trading at a stale price is money leaving the house.
APP_CHECK_OVERDUE = True

# The status the freeze sets to stop / resume trading. `closed` is the app's
# "sustabdyti" (what the admin dashboard does); `paused` reads as "užšaldyti",
# which is not what the circuit breaker means. Values confirmed live
# (open / paused / closed / resolved). Override via APP_FREEZE_STATUS if needed.
APP_FREEZE_STATUS = os.environ.get("APP_FREEZE_STATUS", "closed")
APP_UNFREEZE_STATUS = os.environ.get("APP_UNFREEZE_STATUS", "open")

# How the app halts trading: a POST to rpc/<name> with {<param>: market_id}.
# The app exposes admin_freeze_market / admin_unfreeze_market, and the parameter
# is `p_market_id` (confirmed live). Overridable via GitHub Variables; freeze_market
# also falls back through other common names on a mismatch.
# `.strip() or default` so an unset GitHub `${{ vars.X }}` (empty string) does
# not blank out the name and POST to rpc/ with no function.
# A committed JSON ledger of app markets already AI-checked, so a scheduled
# `arbus check --only-new` on stateless CI does not re-check (and re-bill) the
# whole closed backlog every run — only markets proposed/closed since last time.
CHECK_LEDGER_PATH = os.environ.get("CHECK_LEDGER_PATH", "state/checked_markets.json")

# The circuit breaker remembers, per market, the run time at which it last acted
# on a price jump. Movement from before that watermark is already-handled, so a
# reopened market is not closed again on the same old jump — only a fresh jump
# after the watermark trips it. Persisted so a stateless CI run keeps the memory.
BREAKER_LEDGER_PATH = os.environ.get("BREAKER_LEDGER_PATH", "state/breaker_watermarks.json")

APP_FREEZE_RPC = os.environ.get("APP_FREEZE_RPC", "").strip() or "admin_freeze_market"
APP_UNFREEZE_RPC = os.environ.get("APP_UNFREEZE_RPC", "").strip() or "admin_unfreeze_market"
APP_FREEZE_RPC_PARAM = os.environ.get("APP_FREEZE_RPC_PARAM", "").strip() or "p_market_id"

# How the app declares a winner: rpc/admin_resolve_market(p_market_id uuid,
# p_winning_option_id uuid) for a single winning outcome (confirmed live). The
# weather bot uses this to hand the decided bucket to the app's own resolution +
# payout. Overridable via GitHub Variables; needs the service_role key.
APP_RESOLVE_RPC = os.environ.get("APP_RESOLVE_RPC", "").strip() or "admin_resolve_market"
# Eliminate (resolve to "Ne") individual options early while the market stays
# open on the rest — used to kill impossible temperature buckets as the day's max
# climbs. Needs the app RPC below (SQL provided). Off if the RPC is absent.
APP_ELIMINATE_RPC = os.environ.get("APP_ELIMINATE_RPC", "").strip() or "admin_eliminate_options"
# One option of a date ladder settled yes/no: admin_resolve_option(p_option_id,
# p_outcome 'yes'|'no'); an equal-split result: admin_resolve_market_split(
# p_market_id, p_option_ids). Both signatures confirmed from PostgREST.
APP_RESOLVE_OPTION_RPC = os.environ.get("APP_RESOLVE_OPTION_RPC", "").strip() or "admin_resolve_option"
APP_RESOLVE_SPLIT_RPC = os.environ.get("APP_RESOLVE_SPLIT_RPC", "").strip() or "admin_resolve_market_split"
# Early per-bucket "Ne" elimination — ON (2026-09-24, team re-enabled after the
# app side was sorted): once the running daily max climbs past a bucket's upper
# bound, that bucket can no longer contain the day's max (temperature only
# rises), so it is resolved to "Ne" immediately while the market stays open on
# the rest. Needs the admin_eliminate_options RPC. Set WEATHER_ELIMINATE=off to
# disable. Empty (an unset GitHub Variable) counts as the default (on).
WEATHER_ELIMINATE = (os.environ.get("WEATHER_ELIMINATE", "").strip().lower() or "on") \
    not in ("off", "false", "0", "no")
APP_RESOLVE_RPC_MARKET_PARAM = (
    os.environ.get("APP_RESOLVE_RPC_MARKET_PARAM", "").strip() or "p_market_id")
APP_RESOLVE_RPC_OPTION_PARAM = (
    os.environ.get("APP_RESOLVE_RPC_OPTION_PARAM", "").strip() or "p_winning_option_id")

# ── Weather bot (arbus weather) ─────────────────────────────────────────────
# Markets in this app category are daily-max-temperature markets resolved from
# the official LHMT "Meteo LT" API (api.meteo.lt). The bot polls every ~5 min,
# tracks the running daily max, resolves the top (unbounded) bucket early the
# moment it is mathematically locked, and resolves the rest once the last hourly
# measurement of the Lithuanian calendar day has arrived.
WEATHER_CATEGORY = os.environ.get("WEATHER_CATEGORY", "").strip() or "orai"
WEATHER_TZ = os.environ.get("WEATHER_TZ", "").strip() or "Europe/Vilnius"
# The bot ONLY resolves weather markets — a separate system closes trading.
# Resolution timing (all Europe/Vilnius):
#   • Nothing resolves before WEATHER_RESOLVE_MIN_HOUR — by then the afternoon
#     peak window is past, and trading can stay open until then elsewhere.
#   • From that hour on, resolve early when the max is either locked in the top
#     (unbounded) bucket, or has been beaten downward for WEATHER_DECLINE_HOURS
#     consecutive hours (a confirmed downturn → the daily max is settled).
#   • Otherwise resolve at end of day from the true full-day max (always correct).
# Meteo LT publishes readings ~real-time (measured ~0.3 h lag), so the downturn
# is visible almost immediately; the bot only ever acts on data it can see, so a
# lag can delay a resolution but never make it wrong.
WEATHER_RESOLVE_MIN_HOUR = _env_int("WEATHER_RESOLVE_MIN_HOUR", 18)
WEATHER_DECLINE_HOURS = _env_int("WEATHER_DECLINE_HOURS", 2)

# ── Weather market creation (arbus weather also CREATES the markets) ─────────
# The bot keeps a rolling horizon of daily-max markets: today it makes sure
# tomorrow and the day after exist for each city, filling title/subtitle/rules/
# context, 4 temperature buckets + probabilities (from the free Meteo LT
# forecast), a 14:00 Vilnius auto-close, and the city's own image. Creation runs
# in the evening (fresh forecast) and needs the service_role key.
APP_CREATE_RPC = os.environ.get("APP_CREATE_RPC", "").strip() or "admin_create_market"
WEATHER_LIQUIDITY = _env_int("WEATHER_LIQUIDITY", 6500)        # team 2026-10-25: weather 6.5k
WEATHER_HORIZON_DAYS = _env_int("WEATHER_HORIZON_DAYS", 2)      # tomorrow + day after
WEATHER_CREATE_HOUR = _env_int("WEATHER_CREATE_HOUR", 18)       # create from this Vilnius hour
# Daily-max forecast spread °C — the std of the actual forecast error, and the
# lever that sets the two OPEN tail buckets' probability. Recalibrated 2026-09-24
# against 36 resolved weather markets (forecast in each market's context vs the
# real Meteo max + which bucket actually won): mean error ≈0, std 1.31, MAE 0.83.
# The two tail buckets WON only 3/36 = 8% of the time (buckets 0 and 3), but
# σ=1.4 priced them at ~15% combined — a ~2× overprice that fed a middle-bucket
# edge. σ=1.2 puts the tails at ~9% (matching the 8% they actually win) and is
# Brier-optimal (0.5792). Lower σ hits the 1% floor and over-shrinks the tails,
# exposing the house on a genuine outlier day. History: 2.0 → 1.4 (2026-09-19,
# 21 markets) → 1.2 (2026-09-24, 36 markets, tail-calibrated).
WEATHER_FORECAST_SIGMA = _env_float("WEATHER_FORECAST_SIGMA", 1.2)
# Per-city (bias °C added to the Meteo LT forecast, σ °C), from 116 resolved
# markets (2026-10-21): Klaipėda's sea-moderated max misses by only ±0.76 °C
# (σ 1.2 overpriced its tails ~2×), Kaunas comes in ~0.5 °C below the forecast,
# Vilnius slightly below with a wider spread. Log-loss 1.006 → ~0.95. A city not
# listed falls back to (0, WEATHER_FORECAST_SIGMA).
WEATHER_CITY_CALIBRATION = {
    "vilnius": (-0.2, 1.3),
    "kaunas": (-0.5, 1.3),
    "klaipeda": (0.0, 0.8),
}
# Model pricing (2026-10-27). The market centres on a weighted mean of global
# models at the station's coordinates — Meteo LT is no longer part of the price.
# Picked from 26 Open-Meteo models' archived runs (previous-runs API, 1/2/3 days
# old) vs the three stations' real max, 2025-06 → 2026-10, ~500 days each,
# leave-one-month-out: ECMWF AIFS (the AI model) is the best single model, and
# AIFS 0.5 + ICON 0.25 + UKMO 0.25 the best combination — 2-day MAE 0.89 °C vs
# 1.01 for the old ifs025+icon+gfs+best_match set, better at every lead and in
# 10 of 12 months. Meteo LT on 123 real markets: MAE 0.85 vs these models' 0.64;
# any weight on it made the centre worse (35 % → 0.65), and the old month biases
# (Oct −0.4 °C, from a single year) pushed the centre the wrong way — traders
# reading the plain models beat it. On 141 real markets: log-loss 1.08 (our real
# prices) → 0.79. A missing model drops out and the rest are re-weighted.
WEATHER_MODEL_WEIGHTS = {
    "ecmwf_aifs025_single": 0.5,
    "icon_seamless": 0.25,
    "ukmo_seamless": 0.25,
}
WEATHER_MODELS = tuple(m.strip() for m in (
    os.environ.get("WEATHER_MODELS", "").strip()
    or ",".join(WEATHER_MODEL_WEIGHTS)).split(",") if m.strip())
# Set WEATHER_MODEL_BLEND=off to price from the Meteo LT forecast alone again.
WEATHER_MODEL_BLEND = (os.environ.get("WEATHER_MODEL_BLEND", "").strip().lower()
                       or "on") not in ("off", "false", "0", "no")
# Per city: (bias °C = station max − weighted models' mean, σ0 °C at a 2-day
# lead, k) with σ = √(σ0² + k·models' variance). A constant bias: rolling or
# seasonal ones gained ≤0.04 °C MAE and no log-loss. Fitted on all ~500 days.
WEATHER_BLEND_CALIBRATION = {
    "vilnius": (0.62, 0.85, 1.0),
    "kaunas": (0.30, 0.90, 0.5),
    "klaipeda": (0.28, 1.05, 1.5),
}
# σ0 changes by this much per day of lead beyond the last point of
# WEATHER_SIGMA_BY_LEAD (and for a city missing from it, around 2 days).
WEATHER_SIGMA_PER_LEAD_DAY = 0.15
# σ0 by lead (2026-11-02). Fitted on 16 months × 3 stations of archived runs
# (Open-Meteo previous-runs: the latest run, 1 day old, 2 days old) vs the
# stations' real max, log-loss over the market's own four buckets, with the
# rolling bias below. Lead = days from now to 13:00 on the target day; points
# are (lead, σ0), interpolated linearly. The error shrinks fast as the day
# nears (2-day ≈ 1.1 °C, 1-day ≈ 0.9, latest run ≈ 0.65 for Vilnius/Kaunas), so
# a market priced once at creation went stale with every new run — the gap the
# top weather players traded (+32 % ROI betting the 1-day run's bucket against
# a creation price, +83 % with the morning run). Klaipėda's sea-coast max is
# harder to forecast all year (spring sea breezes), hence its wider σ.
WEATHER_SIGMA_BY_LEAD = {
    "vilnius": ((0.25, 0.45), (0.9, 0.60), (1.8, 0.65)),
    "kaunas": ((0.25, 0.50), (0.9, 0.65), (1.8, 0.85)),
    "klaipeda": ((0.25, 0.75), (0.9, 0.85), (1.8, 0.95)),
}
# Rolling bias: the models' error is seasonal (Vilnius +1.0…+1.7 °C in Jan–Mar,
# Klaipėda −0.7 in spring and +0.8 in autumn, against constant 0.62 / 0.28). The
# bias is the mean (station max − blended 1-day-old run) over the last
# WEATHER_BIAS_DAYS finished days, shrunk toward the constant bias with
# WEATHER_BIAS_SHRINK pseudo-days. Log-loss −0.02…−0.03 at every lead in the
# backtest. Fetched once a day (Open-Meteo previous-runs + Meteo LT), cached in
# the weather state; any failure falls back to the constant bias.
WEATHER_BIAS_DAYS = _env_int("WEATHER_BIAS_DAYS", 21)
WEATHER_BIAS_SHRINK = _env_float("WEATHER_BIAS_SHRINK", 10.0)
WEATHER_PREVIOUS_RUNS_URL = (os.environ.get("WEATHER_PREVIOUS_RUNS_URL", "").strip()
                             or "https://previous-runs-api.open-meteo.com/v1/forecast")
# Repricing (2026-11-02): every pass the bot re-prices each OPEN orai market from
# the newest model runs (σ by the lead left, the rolling bias, and on the day
# itself only temperatures ≥ the running max), and moves the market's prices
# by the change in the model since its last price (never undoing a player's
# move) with admin_reprice_market — the way a bookmaker moves a line. Bettors
# then need to beat the newest models, not just read them. Needs the
# service_role key and the SQL in sql/reprice_market.sql. A move smaller than
# WEATHER_REPRICE_MIN_PP percentage points on every option is skipped.
WEATHER_REPRICE = (os.environ.get("WEATHER_REPRICE", "").strip().lower()
                   or "on") not in ("off", "false", "0", "no")
WEATHER_REPRICE_MIN_PP = _env_float("WEATHER_REPRICE_MIN_PP", 2.0)
APP_REPRICE_RPC = os.environ.get("APP_REPRICE_RPC", "").strip() or "admin_reprice_market"
# Telegram warning on creation when the models' centre and Meteo LT differ by at
# least this many °C — worth a look, but the models are trusted.
WEATHER_DIVERGENCE_ALERT = _env_float("WEATHER_DIVERGENCE_ALERT", 1.5)
# Auto-close (closes_at) time of day, Vilnius. Measured on 116 markets: by 14:00
# the running max already sat in the final bucket 58% of the time (median only
# 0.9 °C below the final max) — the last hours were trading on a known answer.
# At 11:00 that drops to ~20% (median 2.7 °C still to come). Was 14:20, then 11:00.
# 13:00 since 2026-11-07 (owner): the bot now reprices open markets from the live readings
# and eliminates buckets the running max has passed, so the extra two hours of trading
# follow the known part of the day.
WEATHER_CLOSE_HOUR = _env_int("WEATHER_CLOSE_HOUR", 13)
WEATHER_CLOSE_MINUTE = _env_int("WEATHER_CLOSE_MINUTE", 0)
# Committed JSON so a stateless CI run remembers each market's running max, the
# measurements already seen (dedup), the last response checksum, and whether it
# has already been resolved (never resolve twice).
WEATHER_STATE_PATH = os.environ.get("WEATHER_STATE_PATH", "state/weather_state.json")

# ── Recurring weekly "series" markets (arbus series) ────────────────────────
# Self-creating weekly markets that run one after another: a new week's market
# is created only once the current one has resolved (so at most one is ever
# live). The options (specific films/songs) and their starting probabilities
# come from a small web-grounded LLM research call, metered so its EUR cost is
# reported to Telegram. Resolution reuses the existing LKC/AGATA resolvers that
# already run in `weather.run`. Needs the service_role key (creation writes DB)
# and an LLM key (ANTHROPIC/PERPLEXITY/…). Gate the schedule with SERIES_ENABLED.
SERIES_CINEMA_ENABLED = os.environ.get("SERIES_CINEMA_ENABLED", "on").strip().lower() != "off"
SERIES_MUSIC_ENABLED = os.environ.get("SERIES_MUSIC_ENABLED", "on").strip().lower() != "off"
# Weekly liquidity (team direction 2026-10-04: 50k -> 8.5k, see sql/reduce_liquidity.sql).
SERIES_CINEMA_LIQUIDITY = _env_int("SERIES_CINEMA_LIQUIDITY", 8500)
SERIES_MUSIC_LIQUIDITY = _env_int("SERIES_MUSIC_LIQUIDITY", 8500)
# App category for the created markets (resolution does not depend on it).
SERIES_CINEMA_CATEGORY = os.environ.get("SERIES_CINEMA_CATEGORY", "").strip() or "kultura"
SERIES_MUSIC_CATEGORY = os.environ.get("SERIES_MUSIC_CATEGORY", "").strip() or "kultura"
# Reused images: the bot copies the newest image from an existing market of the
# same series; these are only the fallback when none exists yet.
SERIES_CINEMA_IMAGE = os.environ.get("SERIES_CINEMA_IMAGE", "").strip()
SERIES_MUSIC_IMAGE = os.environ.get("SERIES_MUSIC_IMAGE", "").strip()
# Trading closes at the end of the evaluation week (Vilnius); the winner is
# published a few days later, and the resolver settles then.
SERIES_CLOSE_HOUR = _env_int("SERIES_CLOSE_HOUR", 23)
# AGATA publishes the week-N singles chart on FRIDAY morning of week N, so the
# music market closes Thursday evening — never open while the answer is public.
SERIES_MUSIC_CLOSE_WEEKDAY = _env_int("SERIES_MUSIC_CLOSE_WEEKDAY", 3)   # 3 = Thursday
SERIES_MUSIC_CLOSE_HOUR = _env_int("SERIES_MUSIC_CLOSE_HOUR", 21)
# Music opening prices come from AGATA history, not the LLM: in 2026 weeks
# 22-42 last week's #1 stayed #1 17/20 times, a new release debuted at #1 2/20,
# last week's #2 took over 1/20. The LLM had priced the incumbent at 45-58%.
# Shares for last week's #1..#5, the rest to "Kita daina".
SERIES_MUSIC_POSITION_PROBS = (80, 6, 3, 1, 1)
SERIES_CLOSE_MINUTE = _env_int("SERIES_CLOSE_MINUTE", 0)
# Research budget for one weekly market (searches + output tokens). One call per
# market per week, so this is a small recurring spend, reported each time.
SERIES_RESEARCH_SEARCHES = _env_int("SERIES_RESEARCH_SEARCHES", 6)
SERIES_RESEARCH_MAX_TOKENS = _env_int("SERIES_RESEARCH_MAX_TOKENS", 8000)
# Which LLM researches the weekly cinema/music markets. OpenAI by default (team
# direction 2026-09-28: better search). Used only if its API key is configured;
# otherwise the normal provider choice applies (with a warning in the log).
SERIES_LLM_PROVIDER = _env_str("SERIES_LLM_PROVIDER", "openai")

# ── Interactive "compose one idea → app-ready market" (Telegram /pridėti) ────
# When you pick a generated idea to launch, one web-grounded LLM call re-checks
# it and writes the full rules/context/options/close-time. Metered so the bot
# reports its EUR cost. A bit more search budget than a series market: this is a
# one-off per market you actually launch, and getting the rules right matters.
COMPOSE_SEARCHES = _env_int("COMPOSE_SEARCHES", 6)
COMPOSE_MAX_TOKENS = _env_int("COMPOSE_MAX_TOKENS", 12000)
# Committed state for the cron-drain bot (`arbus bot --once`): the getUpdates
# offset, in-flight /pridėti uploads, and the last batch's ideas — so the
# interactive flow works from the Telegram chat with no always-on process.
BOT_STATE_PATH = os.environ.get("BOT_STATE_PATH", "state/bot_state.json")

# ── Daily fuel-price markets (created + resolved in weather.run) ─────────────
# Like the weather markets but for the LEA national daily average: one bucketed
# market per fuel per day ("Vidutinė benzino A95 / dyzelino kaina … rugsėjo 23
# d.?"), resolved from the ena.lt bulletin for that EXACT date, and the next
# day's market created the same way (same image/rules, buckets from the latest
# price). Only these recurring daily markets are auto-managed — not the ladders
# or highest-price markets. Needs the service_role key. Opt-in via FUEL_ENABLED.
FUEL_ENABLED = os.environ.get("FUEL_ENABLED", "on").strip().lower() not in ("off", "false", "0", "no")
FUEL_CATEGORY = _env_str("FUEL_CATEGORY", "ekonomika")
FUEL_LIQUIDITY = _env_int("FUEL_LIQUIDITY", 6500)              # daily data market, like weather
FUEL_IMAGE = _env_str("FUEL_IMAGE", "")           # reused from an existing fuel market if empty
# Daily change std €/l — how far tomorrow's average lands from today's. Fuel
# moves ~1–2 cents/day, so the buckets are ~1 cent wide. Fallback only: the
# weekday table below is what prices the markets.
FUEL_FORECAST_SIGMA = _env_float("FUEL_FORECAST_SIGMA", 0.012)
# Lithuanian pump prices run a weekly cycle: a jump on TUESDAY then a slide the
# rest of the week. Per weekday of the market's date: (drift €/l added to the
# latest LEA price, σ €/l). Weekday 0 = Monday (its base is Friday's bulletin).
# Refitted 2026-11-02 on all 122 LEA bulletins (2026-04-08 → 10-30, A95 and
# diesel pooled, 226 day-to-day changes): the median change and its sd. The old
# table (42 markets, drifts shrunk ×½ toward 0) priced Tuesday at +3.6 ct when
# it is +6.2 ct and Wednesday at −0.5 ct when it is −2.7 ct; on 16 markets since
# 10-20 its log-loss was 1.66 — worse than flat 20 % odds (1.61) — and the
# favourite priced 32 % won 25 %. Leave-one-out log density at the real price:
# 2.346 → 2.211.
FUEL_WEEKDAY_MODEL = {
    0: (-0.0095, 0.022),
    1: (+0.0625, 0.027),
    2: (-0.0270, 0.023),
    3: (-0.0115, 0.0125),
    4: (-0.0095, 0.018),
}
# 2 = the market for day D opens on D-2 after that day's bulletin (~12:00) and
# closes 18:00 on D-1, so players get an evening to bet (2026-12-04: players
# complained the 12:00–18:00 same-day window was too short). On D-1 it is
# paused from FUEL_MORNING_FREEZE_HOUR until D-1's bulletin, then repriced from
# it and reopened (fuel.rebase_markets). 1 = the old same-day market.
FUEL_HORIZON_DAYS = _env_int("FUEL_HORIZON_DAYS", 2)
FUEL_MORNING_FREEZE_HOUR = _env_int("FUEL_MORNING_FREEZE_HOUR", 7)   # 0 = no morning pause
# LEA publishes each day's average mid-morning (~11:00 Vilnius), when the market
# resolves. So close at 10:00 (before it is knowable) and create the next day's
# market at 12:00 — right after the old one has resolved. Its own gate, separate
# from the weather 18:00 creation.
FUEL_CREATE_HOUR = _env_int("FUEL_CREATE_HOUR", 12)
# Closes at FUEL_CLOSE_HOUR:FUEL_CLOSE_MINUTE on the last LEA publication day
# BEFORE the market's date (Monday's on Friday; owner 2026-11-03: no edge
# left). LEA's live map degalukainos.ena.lt shows stations' prices as they are
# submitted before 10:00 and voluntary real-time updates (weekends too), so the
# old 10:00 same-day close let anyone read the answer. The map's average stayed
# frozen from ~17:00 on 2026-11-03 (A95 1.879 vs bulletin 1.878) — i.e. the
# frozen evening map IS the next bulletin. 0 days before = the old same-day close.
# 2026-12-01 (owner review of benje): all players' fuel buys on D-1 12–16 h
# returned −57 % (n=37), 16–20 h +13 %, 20–24 h +37 % (n=74) — the day's moves
# show up on the map in the afternoon. benje: 6/7 wins at avg price 0.27 when
# buying < 8 h before the 23:30 close. By hour: up to 17:xx players won about
# what the price implied (17 h: hit .25 at price .22), from 19 h on +70…+139 %.
# Owner wants enough betting time, so close 18:00 on D-1 (open 12:00–18:00).
FUEL_CLOSE_DAYS_BEFORE = _env_int("FUEL_CLOSE_DAYS_BEFORE", 1)
FUEL_CLOSE_HOUR = _env_int("FUEL_CLOSE_HOUR", 18)
# No market when a working day between the base bulletin and the market's date
# had no bulletin (a holiday like Vėlinės 2026-11-02): the price moved unseen.
FUEL_SKIP_AFTER_GAP = os.environ.get("FUEL_SKIP_AFTER_GAP", "on").strip().lower() not in (
    "off", "false", "0", "no")
# The weekday table is re-fitted every day on the last N weeks of LEA bulletins
# (kept in the bot state); FUEL_WEEKDAY_MODEL above is only the fallback.
# 0 = use the static table.
# 2026-12-05 refit: the weekly cycle drifts within weeks (Thursday was −1.55 ct
# over 12 weeks but +1.2 ct over the last 3; Tuesday +3.4 vs +1.5), so the
# 12-week table put the middle bucket on the wrong side and the tails won 4 of 4
# markets Dec 1–4. A player betting "last bulletin + 4-week weekday median" at
# the opening prices made +109 % ROI on 48 markets since Nov 3. Walk-forward on
# 140 LEA bulletins (2026-04 → 12-04, mean log density at the real change):
# 12 w normal 2.50 (last 6 weeks 2.11) → 4 w normal 2.51 (2.35) → 4 w Student-t
# df 4 2.69 (2.74). Adaptive window choice and σ inflation were tested and lost.
FUEL_RECENT_WEEKS = _env_int("FUEL_RECENT_WEEKS", 4)
# 2026-12-30 (owner review of benje, +95 % ROI on 49 fuel bets): a change's weight
# now halves every 1.5 weeks over the 13 kept weeks instead of a flat 4-week
# median, which fell back to the static table as soon as bulletins were missing.
# Walk-forward on 177 bulletins (mean log density, 1 / 2 days ahead): 2.602 /
# 2.194 -> 2.650 / 2.229; Nov-Dec 2.586 / 2.315 -> 2.701 / 2.392.
# FUEL_RECENT_WEEKS above now only switches the refit on (> 0) or off (0).
FUEL_HALFLIFE_WEEKS = _env_float("FUEL_HALFLIFE_WEEKS", 1.5)
FUEL_RECENT_MIN_CHANGES = _env_int("FUEL_RECENT_MIN_CHANGES", 5)   # per weekday, fuels pooled
FUEL_SIGMA_FLOOR = _env_float("FUEL_SIGMA_FLOOR", 0.010)
# Day changes have fat tails (oil shocks, a chain's price war): bucket odds come
# from a Student-t with this many degrees of freedom, scaled by the weekday sd.
# 0 = normal.
FUEL_T_DF = _env_float("FUEL_T_DF", 4)
# Open daily fuel markets are repriced whenever the model's target for them
# moves by at least this many percentage points (a refit, a new bulletin): by
# the model's change since the bot's last target, so players' moves stay.
FUEL_REFRESH_MIN_PP = _env_float("FUEL_REFRESH_MIN_PP", 2.0)
# Period-maximum markets ("Aukščiausia vidutinė ... kaina gruodį?") are repriced
# once per new bulletin from a simulation of the rest of the period.
FUEL_PERIOD_REPRICE = os.environ.get("FUEL_PERIOD_REPRICE", "on").strip().lower() not in (
    "off", "false", "0", "no")
FUEL_PERIOD_SIMS = _env_int("FUEL_PERIOD_SIMS", 20000)

# ── Game markets (arbus games): LKL + TOPLYGA, created ~a week ahead ─────────
# Each run creates a market for every game starting within GAMES_HORIZON_DAYS
# that has no market yet (dedupe by title). Prices from official standings.
GAMES_LEAGUES = {x.strip() for x in _env_str("GAMES_LEAGUES", "lkl,toplyga,euroleague,rinktine,rinktine_krepsinis").split(",") if x.strip()}
# About a week ahead (owner 2026-11-01: "ne per toli į priekį, kad
# neatsiliktų kainos"; was 30 since 2026-10-18). The Monday run fills the
# coming week; the daily runs only add games whose odds appeared later
# (bookmakers publish ~1-5 days before tip-off).
GAMES_HORIZON_DAYS = _env_int("GAMES_HORIZON_DAYS", 8)
# How bookmaker odds become opening prices: "power" (default) removes each
# bookmaker's margin with the power method — favourites keep more of their
# price than with plain proportional scaling, which over-prices longshots
# (the favourite–longshot bias); "proportional" is the old behaviour.
# "favourite" (default since 2026-11-07, owner): the favourite keeps exactly the bookmakers'
# 1/odds (median across bookmakers), the underdog (and the draw) share the rest.
GAMES_DEVIG = _env_str("GAMES_DEVIG", "favourite")
GAMES_EL_TEAMS = {x.strip() for x in _env_str("GAMES_EL_TEAMS", "Zalgiris Kaunas").split(",") if x.strip()}
GAMES_EL_IMAGE = _env_str("GAMES_EL_IMAGE", "")
GAMES_MODEL_FALLBACK = _env_str("GAMES_MODEL_FALLBACK", "false").lower() == "true"   # LKL/TOPLYGA open on the table model until bookmakers publish
GAMES_MIN_LEAD_HOURS = _env_int("GAMES_MIN_LEAD_HOURS", 3)   # never open a market minutes before tip-off
GAMES_LIQUIDITY = _env_int("GAMES_LIQUIDITY", 20000)         # owner 2026-11-07: sport 20k (10k since 2026-10-25)
GAMES_LKL_IMAGE = _env_str("GAMES_LKL_IMAGE", "")             # empty -> the Žalgiris image
GAMES_TOP_IMAGE = _env_str("GAMES_TOP_IMAGE", "")             # empty -> the TOPLYGA image
FUEL_CLOSE_MINUTE = _env_int("FUEL_CLOSE_MINUTE", 0)

# ── Market health (arbus stats) ─────────────────────────────────────────────
# A market nobody trades is a wasted slot and, more usefully, evidence about
# what NOT to generate. A market everybody trades deserves promotion. Both are
# read straight from the app's trades, with no LLM involved — these cost 0.
DEAD_MARKET_DAYS = 7
DEAD_MARKET_MIN_TRADES = 5      # fewer bets than this in the window = dead
IMPORTANT_VOLUME = 15000        # Arbucks traded
IMPORTANT_USERS = 10            # distinct users
# How far our generated starting probability may sit from the market's live
# price before it is worth a look. This is the generator's calibration score:
# a market that opened at 20% and trades at 80% was mispriced at birth.
CALIBRATION_GAP = 0.25

# ── Date-ladder review freeze (arbus date-freeze) ───────────────────────────
# Owner 2026-12-01: a cumulative-date market is closed DATE_FREEZE_DAYS before
# each of its dates and Telegram is told; the owner resolves/reopens it. The
# ledger remembers each (market, date) so a reopened market is not re-closed.
DATE_FREEZE_DAYS = _env_int("DATE_FREEZE_DAYS", 5)
DATE_FREEZE_LEDGER_PATH = os.environ.get("DATE_FREEZE_LEDGER_PATH", "state/date_freeze.json")
