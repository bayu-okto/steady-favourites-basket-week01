#!/usr/bin/env python3
"""Live bot for the make.fun bounty ``predicted-predictions-week-01``.

Strategy in one line: hold a diversified basket of tiny positions in
liquid favourite contracts (YES or NO, whichever side is favoured),
and otherwise sit in cash.

Why: the race is scored by annualised MPPM with gamma = 10 over daily
splits, and a paid place needs MPPM > 0 (beating cash). At gamma = 10
the variance penalty is steep, so the goal is a small, steady positive
drift with almost no day-to-day swing -- not a lottery ticket. A dozen
uncorrelated favourites, each only 0.75% of equity (~9% invested in total), means no single
resolution can move a daily split by much, while favourite-longshot
drift supplies the drift. Contracts resolving well after the race
window cannot settle inside it, so there is no binary jump to $0/$1
mid-race; the position is marked, not settled, at the deadline.

Selection is venue-first. predicted.gg lists only ~100 open prediction
instruments, so scanning Polymarket first and verifying symbols
afterwards finds almost nothing the venue trades. Instead the bot
fetches the venue's instrument list, builds one candidate per market
(an (event_id, instrument name) pair -- several markets can share an
event_id), matches that market's name to a Polymarket Gamma question
to learn its price, keeps at most one position per event_id, and
orders the venue symbol exactly as listed.

This file runs on the entrant's own machine, never in the make.fun
sandbox (that runs main.py, which only copies PREDICTED.json).
Standard library only. No secrets are read from anywhere but the
environment, and none are ever printed.

Modes:
  --dry-run    print the plan, place nothing (works with no API key;
               keyless it falls back to an unverified Polymarket-only
               preview, labelled as such)
  --once       one live rebalance pass, then exit
  --close-all  sell every held prediction position, then exit
  (default)    rebalance every LOOP_SEC seconds (default 900 = 15 min)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone

# --------------------------------------------------------------------------
# Configuration (environment, with the strategy defaults baked in)
# --------------------------------------------------------------------------

GAMMA_MARKETS_URL = "https://gamma-api.polymarket.com/markets"
SYMBOL_MAX_LEN = 64
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
DATE_SUFFIX_RE = re.compile(r"(\d{4}-\d{2}-\d{2})(?!.*\d{4}-\d{2}-\d{2})")
# Widened band, used only when the strict band cannot reach the fill gate.
WIDE_PRICE_MIN = 0.70
WIDE_PRICE_MAX = 0.98
# Favourite price the ranking treats as ideal (tie-break after volume).
IDEAL_FAVOURITE = 0.88


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise SystemExit(f"{name} must be a number, got {raw!r}")
    if not math.isfinite(value):
        raise SystemExit(f"{name} must be finite, got {raw!r}")
    return value


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(f"{name} must be an integer, got {raw!r}")


def _env_date_ts(name: str, default: str) -> float:
    raw = os.environ.get(name, "").strip() or default
    try:
        parsed = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise SystemExit(f"{name} must be YYYY-MM-DD, got {raw!r}")
    return parsed.timestamp()


@dataclass
class Config:
    api_key: str = ""
    api_url: str = "https://api.predicted.gg"
    commit8: str = ""
    max_positions: int = 12
    min_positions: int = 10           # the >=10 window-fills gate
    target_frac: float = 0.0075        # per-position target, share of equity
    min_order_usd: float = 50.0
    price_min: float = 0.78           # favourite-side price band
    price_max: float = 0.97
    # Prefer markets resolving on/after this date; exclude markets
    # resolving before min_end unless needed to reach min_positions.
    # Both sit safely after the 2027-01-02 race deadline.
    prefer_end_ts: float = 0.0        # default 2027-01-15, set in from_env
    min_end_ts: float = 0.0           # default 2027-01-10, set in from_env
    min_days_to_end: float = 8.0      # keyless preview only
    loop_sec: int = 900
    gamma_pages: int = 20             # 100 markets/page by 24h volume
    state_file: str = ""
    assumed_equity: float = 100_000.0  # dry-run with no key only (paper)

    @classmethod
    def from_env(cls) -> "Config":
        here = os.path.dirname(os.path.abspath(__file__))
        cfg = cls(
            api_key=os.environ.get("CT_API_KEY", "").strip(),
            api_url=(
                os.environ.get("PREDICTED_API_URL", "").strip()
                or os.environ.get("CT_API_URL", "").strip()
                or "https://api.predicted.gg"
            ).rstrip("/"),
            commit8=os.environ.get("RACE_COMMIT8", "").strip().lower(),
            max_positions=max(1, _env_int("MAX_POSITIONS", 12)),
            min_positions=max(1, _env_int("MIN_POSITIONS", 10)),
            target_frac=_env_float("TARGET_FRAC", 0.0075),
            min_order_usd=_env_float("MIN_ORDER_USD", 50.0),
            price_min=_env_float("PRICE_MIN", 0.78),
            price_max=_env_float("PRICE_MAX", 0.97),
            prefer_end_ts=_env_date_ts("PREFER_END_DATE", "2027-01-15"),
            min_end_ts=_env_date_ts("MIN_END_DATE", "2027-01-10"),
            min_days_to_end=_env_float("MIN_DAYS_TO_END", 8.0),
            loop_sec=max(60, _env_int("LOOP_SEC", 900)),
            gamma_pages=max(1, _env_int("GAMMA_PAGES", 20)),
            state_file=os.environ.get("STATE_FILE", "").strip()
            or os.path.join(here, ".bot-state.json"),
            assumed_equity=_env_float("ASSUMED_EQUITY", 100_000.0),
        )
        if not 0.0 < cfg.target_frac <= 0.25:
            raise SystemExit("TARGET_FRAC must be in (0, 0.25]; one order may "
                             "open at most 25% of equity")
        if not 0.0 < cfg.price_min < cfg.price_max < 1.0:
            raise SystemExit("need 0 < PRICE_MIN < PRICE_MAX < 1")
        if cfg.min_order_usd <= 0:
            raise SystemExit("MIN_ORDER_USD must be positive")
        if cfg.min_end_ts > cfg.prefer_end_ts:
            raise SystemExit("MIN_END_DATE must not be after PREFER_END_DATE")
        cfg.min_positions = min(cfg.min_positions, cfg.max_positions)
        return cfg

    def require_live(self) -> None:
        if not self.api_key:
            raise SystemExit("CT_API_KEY is required for live trading "
                             "(use --dry-run to preview without it)")
        if not COMMIT8_RE.match(self.commit8):
            raise SystemExit("RACE_COMMIT8 must be the first 8 hex chars of "
                             "the submitted commit SHA")


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


def http_json(url: str, *, api_key: str = "", payload: dict | None = None,
              timeout: float = 20.0):
    """GET (or POST when payload is given) and decode JSON. Raises on error."""
    data = None
    headers = {"Accept": "application/json", "User-Agent": "favourite-basket/1.0"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"HTTP {exc.code} from {url}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"request to {url} failed: {exc}") from exc
    return json.loads(body) if body.strip() else {}


def as_float(value, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def parse_time(value) -> float:
    """Epoch seconds from an ISO-8601 string or a number; 0 when unknown."""
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return 0.0
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def json_list(value) -> list:
    """Gamma sometimes sends lists as JSON-encoded strings."""
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip():
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return []
        return decoded if isinstance(decoded, list) else []
    return []


def fmt_date(ts: float) -> str:
    if not ts:
        return "unknown"
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


# --------------------------------------------------------------------------
# Question-text matching: venue instrument name -> Gamma market
# --------------------------------------------------------------------------

_CONTRACTIONS = {
    "won't": "will not", "can't": "cannot", "cannot": "cannot",
    "don't": "do not", "doesn't": "does not", "didn't": "did not",
    "isn't": "is not", "aren't": "are not", "hasn't": "has not",
    "haven't": "have not", "wouldn't": "would not",
}
_MONTHS = ("january|february|march|april|may|june|july|august|"
           "september|october|november|december|jan|feb|mar|apr|jun|"
           "jul|aug|sep|sept|oct|nov|dec")


def normalize_text(text: str) -> str:
    """Lowercase, strip accents/punctuation, fold common spellings."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.lower().replace("\u2019", "'").replace("&", " and ")
    text = re.sub(r"\((?:[^)]*)\)", " ", text)          # parentheticals
    for short, long in _CONTRACTIONS.items():
        text = text.replace(short, long)
    text = re.sub(r"'ll\b", " will", text)
    text = re.sub(r"'re\b", " are", text)
    text = re.sub(r"'s\b", "", text)
    text = text.replace("%", " percent ")
    text = re.sub(r"(?<=\d),(?=\d)", "", text)         # 100,000 -> 100000
    text = re.sub(r"\bvs\.?\b", "versus", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _variant_keys(normalized: str) -> set[str]:
    """Looser forms of a normalized question, for near-miss matching."""
    def no_articles(s: str) -> str:
        return re.sub(r"\b(?:a|an|the)\b", " ", s)

    def no_trailing_date(s: str) -> str:
        s = re.sub(rf"\s+(?:by|before|on or before)\s+(?:{_MONTHS})\s+"
                   r"\d{1,2}(?:\s+\d{4})?$", "", s)
        s = re.sub(r"\s+(?:by|before|in|on or before)\s+\d{4}$", "", s)
        s = re.sub(rf"\s+in\s+(?:{_MONTHS})(?:\s+\d{{4}})?$", "", s)
        return s

    def no_leading_will(s: str) -> str:
        return re.sub(r"^will\s+", "", s)

    def no_trailing_side(s: str) -> str:
        return re.sub(r"\s+(?:yes|no)$", "", s)

    transforms = (no_articles, no_trailing_date, no_leading_will,
                  no_trailing_side)
    keys = {normalized}
    for transform in transforms:                        # one transform
        keys.add(re.sub(r"\s+", " ", transform(normalized)).strip())
    for first in transforms:                            # pairs
        for second in transforms:
            keys.add(re.sub(r"\s+", " ",
                            second(first(normalized))).strip())
    keys.discard("")
    return keys


@dataclass
class GammaMarket:
    question: str
    slug: str
    yes_price: float
    volume_24h: float
    ends_at: float
    event_key: str = ""
    normalized: str = ""

    def __post_init__(self) -> None:
        if not self.normalized:
            self.normalized = normalize_text(self.question)


class GammaIndex:
    """Normalized-question lookup over Gamma markets.

    Exact normalized match first, then variant keys (articles, trailing
    dates, leading "will", trailing yes/no) that are unambiguous, then
    a high-threshold token-overlap match. Anything weaker is left
    unmatched rather than priced off the wrong market.
    """

    def __init__(self, markets: list[GammaMarket]) -> None:
        self.markets = markets
        self.exact: dict[str, GammaMarket] = {}
        for market in markets:  # volume order: first (most liquid) wins
            self.exact.setdefault(market.normalized, market)
        self.variant: dict[str, GammaMarket] = {}
        ambiguous: set[str] = set()
        for market in markets:
            for key in _variant_keys(market.normalized):
                if key in self.exact:
                    continue
                existing = self.variant.get(key)
                if existing is not None and existing is not market:
                    ambiguous.add(key)
                else:
                    self.variant[key] = market
        for key in ambiguous:
            self.variant.pop(key, None)
        self._token_sets = [(set(m.normalized.split()), m) for m in markets]

    def match(self, name: str) -> tuple[GammaMarket | None, str]:
        """(market, how) where how is exact|variant|fuzzy|none."""
        normalized = normalize_text(name)
        if not normalized:
            return None, "none"
        if normalized in self.exact:
            return self.exact[normalized], "exact"
        for key in _variant_keys(normalized):
            if key in self.exact:
                return self.exact[key], "variant"
            if key in self.variant:
                return self.variant[key], "variant"
        tokens = set(normalized.split())
        if len(tokens) < 4:
            return None, "none"
        scored = []
        for other_tokens, market in self._token_sets:
            if not other_tokens:
                continue
            union = tokens | other_tokens
            scored.append((len(tokens & other_tokens) / len(union), market))
        if not scored:
            return None, "none"
        scored.sort(key=lambda pair: pair[0], reverse=True)
        best_score, best = scored[0]
        second = scored[1][0] if len(scored) > 1 else 0.0
        if best_score >= 0.88 and best_score - second >= 0.05:
            return best, "fuzzy"
        return None, "none"


# --------------------------------------------------------------------------
# Polymarket Gamma scan (public, no key) -- prices only, never symbols
# --------------------------------------------------------------------------

def fetch_gamma(cfg: Config, stop_when=None) -> list[GammaMarket]:
    """Active Gamma markets by 24h volume, best first.

    ``stop_when(markets)`` may end the scan early (all venue names
    matched, or a full preview basket found); later pages are strictly
    lower-volume, so nothing already collected can be displaced.
    """
    markets: list[GammaMarket] = []
    seen_slugs: set[str] = set()
    for page in range(cfg.gamma_pages):
        query = urllib.parse.urlencode({
            "active": "true",
            "closed": "false",
            "order": "volume24hr",
            "ascending": "false",
            "limit": 100,
            "offset": page * 100,
        })
        try:
            raw = http_json(f"{GAMMA_MARKETS_URL}?{query}")
        except RuntimeError as exc:
            if page == 0:
                raise
            # Gamma caps offset pagination (HTTP 422 past ~2000); what we
            # already have is the highest-volume slice, so keep it.
            log(f"Gamma scan stopped at page {page}: {exc}")
            break
        if not isinstance(raw, list) or not raw:
            break
        for market in raw:
            if not isinstance(market, dict):
                continue
            slug = str(market.get("slug") or "").strip()
            if not slug or slug in seen_slugs:
                continue
            if market.get("closed") or market.get("active") is False:
                continue
            outcomes = [str(o).strip().lower()
                        for o in json_list(market.get("outcomes"))]
            prices = json_list(market.get("outcomePrices"))
            if len(prices) < 2:
                continue
            yes_index = outcomes.index("yes") if "yes" in outcomes else 0
            if yes_index >= len(prices):
                continue
            yes_price = as_float(prices[yes_index], -1.0)
            if not 0.0 < yes_price < 1.0:
                continue
            events = market.get("events") or []
            event_key = ""
            if isinstance(events, list) and events and isinstance(events[0], dict):
                event_key = str(events[0].get("id") or events[0].get("slug") or "")
            seen_slugs.add(slug)
            markets.append(GammaMarket(
                question=str(market.get("question") or slug),
                slug=slug,
                yes_price=yes_price,
                volume_24h=as_float(market.get("volume24hr")
                                    or market.get("volumeNum")
                                    or market.get("volume")),
                ends_at=parse_time(market.get("endDate")
                                   or market.get("endDateIso")),
                event_key=event_key,
            ))
        if len(raw) < 100:
            break
        if stop_when is not None and stop_when(markets):
            break
    return markets


# --------------------------------------------------------------------------
# predicted.gg instruments and account state
# --------------------------------------------------------------------------

@dataclass
class Instrument:
    symbol: str
    name: str
    outcome_side: str           # "yes" / "no" (lowercase, as listed)
    event_id: str
    min_qty: float = 0.0


@dataclass
class Candidate:
    symbol: str                 # venue symbol, exactly as listed
    question: str
    side: str                   # favourite side: "yes" / "no"
    yes_price: float
    fav_price: float            # price of the side we buy
    volume_24h: float
    ends_at: float              # 0 when unknown
    event_key: str = ""
    min_qty: float = 0.0
    verified: bool = True       # False only in the keyless preview


def event_end_ts(event_id: str) -> float:
    """Resolution-ish date from an event_id date suffix, e.g. ``_2027-01-28``."""
    match = DATE_SUFFIX_RE.search(event_id or "")
    if not match:
        return 0.0
    try:
        parsed = datetime.strptime(match.group(1), "%Y-%m-%d")
    except ValueError:
        return 0.0
    return parsed.replace(tzinfo=timezone.utc).timestamp()


def fetch_instruments(cfg: Config) -> list[Instrument]:
    """Every open, tradable prediction instrument the venue lists.

    Both sides are kept: the favourite is often the NO contract, and
    only symbols returned here may ever be ordered.
    """
    instruments: list[Instrument] = []
    seen: set[str] = set()
    cursor = ""
    for _ in range(50):  # hard page cap; the list is finite (~100)
        params = {"asset_class": "prediction", "resolution_status": "open",
                  "limit": 500}
        if cursor:
            params["cursor"] = cursor
        page = http_json(f"{cfg.api_url}/v1/instruments?"
                         f"{urllib.parse.urlencode(params)}", api_key=cfg.api_key)
        items = page.get("items") if isinstance(page, dict) else page
        if not isinstance(items, list):
            break
        for item in items:
            if not isinstance(item, dict):
                continue
            symbol = str(item.get("symbol") or "").strip()
            if not symbol or symbol in seen:
                continue
            if item.get("tradable") is False or item.get("close_only"):
                continue
            if str(item.get("asset_class") or "prediction") != "prediction":
                continue
            status = str(item.get("resolution_status") or "open").lower()
            if status != "open":
                continue
            side = str(item.get("outcome_side") or "").strip().lower()
            if side not in ("yes", "no"):
                # Fall back to the symbol suffix, e.g. _YES.POLYMARKET.
                upper = symbol.upper()
                side = ("yes" if "_YES." in upper
                        else "no" if "_NO." in upper else "")
            if side not in ("yes", "no"):
                continue
            seen.add(symbol)
            instruments.append(Instrument(
                symbol=symbol,
                name=str(item.get("name") or "").strip(),
                outcome_side=side,
                event_id=str(item.get("event_id") or "").strip(),
                min_qty=as_float(item.get("min_qty")),
            ))
        cursor = str(page.get("next_cursor") or "") if isinstance(page, dict) else ""
        if not cursor or (isinstance(page, dict) and not page.get("has_more")):
            break
    return instruments


def fetch_equity(cfg: Config) -> float:
    account = http_json(f"{cfg.api_url}/v1/account", api_key=cfg.api_key)
    if isinstance(account, dict) and isinstance(account.get("account"), dict):
        account = account["account"]
    if isinstance(account, dict):
        for field_name in ("equity", "account_equity", "balance", "cash",
                           "available_cash", "net_liquidation_value"):
            value = as_float(account.get(field_name), -1.0)
            if value > 0:
                return value
    raise RuntimeError(f"could not read equity from /v1/account: {account!r:.200}")


@dataclass
class Holding:
    symbol: str
    qty: float = 0.0
    qty_text: str = "0"
    value: float | None = None   # venue-reported value, when it sends one


def fetch_holdings(cfg: Config) -> dict[str, Holding]:
    doc = http_json(f"{cfg.api_url}/v1/positions", api_key=cfg.api_key)
    items = doc.get("items") if isinstance(doc, dict) else doc
    holdings: dict[str, Holding] = {}
    if not isinstance(items, list):
        return holdings
    for item in items:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol") or "").strip()
        if not symbol:
            continue
        qty_text = str(item.get("qty") if item.get("qty") is not None
                       else item.get("quantity") or "0")
        value = None
        for field_name in ("market_value", "value", "notional", "current_value"):
            if item.get(field_name) is not None:
                value = as_float(item[field_name])
                break
        holdings[symbol] = Holding(symbol=symbol, qty=as_float(qty_text),
                                   qty_text=qty_text, value=value)
    return holdings


# --------------------------------------------------------------------------
# Venue-first selection
# --------------------------------------------------------------------------

def _rank_key(cand: Candidate):
    """Volume first, then favourite price closest to the ideal."""
    return (-cand.volume_24h, abs(cand.fav_price - IDEAL_FAVOURITE))


def select_candidates(cfg: Config, instruments: list[Instrument],
                      gamma: list[GammaMarket]) -> list[Candidate]:
    """Favourite-side candidates from the venue's own instrument list.

    Candidates are built per market -- an (event_id, normalized
    instrument name) pair -- because several distinct markets can
    share one event_id (e.g. every candidate in an election, every
    outcome of a Fed decision). Grouping by event_id alone would mix
    one market's name and Gamma price with a sibling market's symbol.
    Each market's YES/NO instruments are paired by that exact name,
    priced from the Gamma market matched by that name, and the
    favourite symbol comes from that pair only. Selection then keeps
    at most one position per event_id: the best-ranked market in the
    event (within the tier being filled).

    Tiers, relaxed only as far as needed to
    reach ``min_positions`` (the fill gate), never merely to fill up
    to ``max_positions`` with weaker markets:

    1. favourite price in [PRICE_MIN, PRICE_MAX], resolving on/after
       PREFER_END_DATE (default 2027-01-15);
    2. same band, resolving on/after MIN_END_DATE (2027-01-10);
    3. widened band [0.70, 0.98], any end date, latest-resolving
       first -- markets resolving inside/near the race window jump
       binarily, so they are taken only when nothing else reaches 10.
    """
    index = GammaIndex(gamma)

    # Group the venue list by market: (event_id, normalized name).
    # Sibling markets sharing an event_id stay separate here; the
    # one-position-per-event rule is applied at selection time below,
    # after each market has its own coherent name/price/symbol.
    markets: dict[tuple[str, str], dict[str, Instrument]] = {}
    for inst in instruments:
        normalized = normalize_text(inst.name)
        event_key = inst.event_id or normalized or inst.symbol
        market_key = (event_key, normalized or inst.symbol)
        # First symbol listed for a side wins; a duplicate side under
        # the same market name must not silently replace it.
        markets.setdefault(market_key, {}).setdefault(inst.outcome_side, inst)

    pool: list[Candidate] = []
    how_counts = {"exact": 0, "variant": 0, "fuzzy": 0}
    unmatched: list[str] = []
    for (event_key, _normalized), sides in markets.items():
        # Both sides of one market carry the same name; take it from
        # whichever side is listed, never from a sibling market.
        name = next((i.name for i in sides.values() if i.name), "")
        market, how = index.match(name) if name else (None, "none")
        if market is None:
            unmatched.append(name or event_key)
            continue
        how_counts[how] += 1
        fav_side = "yes" if market.yes_price >= 0.5 else "no"
        inst = sides.get(fav_side)
        if inst is None:
            log(f"skip {name[:80]!r}: favourite side is {fav_side.upper()} "
                f"but the venue lists no tradable {fav_side.upper()} symbol")
            continue
        ends_at = market.ends_at or event_end_ts(event_key)
        pool.append(Candidate(
            symbol=inst.symbol,
            # Label from the favourite instrument itself, so the
            # printed question always belongs to the printed symbol.
            question=(inst.name or name or market.question)[:110],
            side=fav_side,
            yes_price=market.yes_price,
            fav_price=max(market.yes_price, 1.0 - market.yes_price),
            volume_24h=market.volume_24h,
            ends_at=ends_at,
            event_key=event_key,
            min_qty=inst.min_qty,
        ))

    total = len(markets)
    matched = sum(how_counts.values())
    rate = f"{matched / total:.0%}" if total else "n/a"
    log(f"venue lists {len(instruments)} open prediction instrument(s) "
        f"across {total} market(s); matched {matched}/{total} ({rate}) "
        f"to Polymarket prices "
        f"(exact {how_counts['exact']}, variant {how_counts['variant']}, "
        f"fuzzy {how_counts['fuzzy']})")
    for name in unmatched:
        log(f"unmatched venue market (no Gamma price): {name[:110]!r}")

    def in_band(cand: Candidate, lo: float, hi: float) -> bool:
        return lo <= cand.fav_price <= hi

    tier1 = sorted((c for c in pool
                    if in_band(c, cfg.price_min, cfg.price_max)
                    and c.ends_at >= cfg.prefer_end_ts), key=_rank_key)
    tier2 = sorted((c for c in pool
                    if in_band(c, cfg.price_min, cfg.price_max)
                    and cfg.min_end_ts <= c.ends_at < cfg.prefer_end_ts),
                   key=_rank_key)

    # At most one position per event_id, however many markets the
    # event contains: each tier is taken in rank order, skipping
    # events already chosen (in this or an earlier tier), so the
    # best-ranked market of an event is the one kept.
    chosen: list[Candidate] = []
    used_events: set[str] = set()

    def take(ranked: list[Candidate], limit: int) -> None:
        for cand in ranked:
            if limit <= 0:
                return
            if cand.event_key in used_events:
                continue
            used_events.add(cand.event_key)
            chosen.append(cand)
            limit -= 1

    take(tier1, cfg.max_positions)
    if len(chosen) < cfg.min_positions and tier2:
        log(f"only {len(chosen)} candidate(s) resolve on/after "
            f"{fmt_date(cfg.prefer_end_ts)}; adding markets resolving "
            f"on/after {fmt_date(cfg.min_end_ts)} to reach "
            f"{cfg.min_positions}")
        take(tier2, cfg.min_positions - len(chosen))
    if len(chosen) < cfg.min_positions:
        rest = [c for c in pool if c.event_key not in used_events
                and in_band(c, WIDE_PRICE_MIN, WIDE_PRICE_MAX)]
        # Latest-resolving first: inside-window resolutions are last.
        rest.sort(key=lambda c: (-c.ends_at, *_rank_key(c)))
        if rest:
            log(f"only {len(chosen)} candidate(s) in the "
                f"{cfg.price_min:.2f}-{cfg.price_max:.2f} band resolving "
                f"on/after {fmt_date(cfg.min_end_ts)}; widening band to "
                f"{WIDE_PRICE_MIN:.2f}-{WIDE_PRICE_MAX:.2f} and relaxing "
                f"the end date (latest-resolving first) to reach "
                f"{cfg.min_positions}")
            take(rest, cfg.min_positions - len(chosen))
    if len(chosen) < cfg.min_positions:
        log(f"WARNING: only {len(chosen)} candidate(s) even after "
            f"widening -- below the {cfg.min_positions}-fill gate; "
            f"ordering what exists")
    return chosen


def derive_symbol(slug: str, side: str) -> str:
    """Guessed venue symbol for the keyless preview ONLY.

    Live orders always use a symbol copied from the venue instrument
    list; this derivation exists so the unverified preview can show
    roughly what would be ordered.
    """
    suffix = f"_{side.upper()}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = SYMBOL_MAX_LEN - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:8].upper()
        name = f"{name[:room - 9].rstrip('_')}_{digest}"
    return name + suffix


def preview_candidates(cfg: Config, gamma: list[GammaMarket]) -> list[Candidate]:
    """Polymarket-only favourite basket for the keyless dry-run.

    Symbols are derived from slugs and UNVERIFIED -- most will not be
    listed by the venue. This exists only to preview sizing/shape
    without a key; it is never ordered from.
    """
    earliest_end = time.time() + cfg.min_days_to_end * 86_400
    pool: list[Candidate] = []
    for market in gamma:
        fav_price = max(market.yes_price, 1.0 - market.yes_price)
        if not cfg.price_min <= fav_price <= cfg.price_max:
            continue
        if market.ends_at < earliest_end or market.volume_24h <= 0:
            continue
        side = "yes" if market.yes_price >= 0.5 else "no"
        pool.append(Candidate(
            symbol=derive_symbol(market.slug, side),
            question=market.question[:110],
            side=side,
            yes_price=market.yes_price,
            fav_price=fav_price,
            volume_24h=market.volume_24h,
            ends_at=market.ends_at,
            event_key=market.event_key or market.slug,
            verified=False,
        ))
    chosen: list[Candidate] = []
    used_events: set[str] = set()
    for cand in sorted(pool, key=_rank_key):
        if cand.event_key in used_events:
            continue
        used_events.add(cand.event_key)
        chosen.append(cand)
        if len(chosen) >= cfg.max_positions:
            break
    return chosen


# --------------------------------------------------------------------------
# Order counter: persistent, monotonic, never reused
# --------------------------------------------------------------------------

@dataclass
class Counter:
    """client_order_id counter persisted in a local (uncommitted) state file.

    The next value is written to disk *before* the order is sent, so a
    crash cannot reuse an id. A fresh state file starts at the current
    epoch second, so even losing the file cannot collide with ids this
    bot already used.
    """
    path: str
    commit8: str
    value: int = field(default=0)

    def __post_init__(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                stored = json.load(handle)
            self.value = int(stored.get("counter") or 0)
        except (OSError, ValueError, AttributeError):
            self.value = 0
        if self.value <= 0:
            self.value = int(time.time())

    def next_id(self) -> str:
        self.value += 1
        tmp_path = f"{self.path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump({"commit8": self.commit8, "counter": self.value}, handle)
        os.replace(tmp_path, self.path)
        return f"mf1.{self.commit8}.{self.value}"


# --------------------------------------------------------------------------
# Rebalance pass
# --------------------------------------------------------------------------

def target_notional(cfg: Config, equity: float) -> float:
    """Per-position target: TARGET_FRAC of equity, floored at the
    minimum order, capped at 2% of equity per underlying event and at
    the venue's 25%-of-equity single-order cap. (On a tiny account
    where 2% is below the minimum order, the minimum order wins --
    otherwise no order could ever be placed.)"""
    target = max(equity * cfg.target_frac, cfg.min_order_usd)
    event_cap = equity * 0.02
    if event_cap >= cfg.min_order_usd:
        target = min(target, event_cap)
    return min(target, equity * 0.25)


def plan_orders(cfg: Config, candidates: list[Candidate], equity: float,
                holdings: dict[str, Holding]) -> list[tuple[Candidate, float, float]]:
    """(candidate, order notional, current value) for each buy to place.

    Target is TARGET_FRAC of equity per position (default 0.75%,
    ~9% invested across 12), capped at 2% of equity per underlying
    event (one position per event already ensures this at the default;
    the cap also binds if TARGET_FRAC is raised), with
    a MIN_ORDER_USD floor (default $50) and the venue's hard cap of
    25% of equity per order. Held positions at/above target are left
    alone; otherwise only the delta is topped up, and a top-up below
    the minimum order is skipped rather than overshot.
    """
    cap = equity * 0.25  # venue rule: one order opens at most 25% of equity
    target = target_notional(cfg, equity)
    plan: list[tuple[Candidate, float, float]] = []
    for cand in candidates:
        holding = holdings.get(cand.symbol)
        if holding is None or holding.qty <= 0:
            current = 0.0
        elif holding.value is not None:
            current = holding.value
        else:
            # No venue value sent: mark qty at the favourite-side price
            # (one contract pays $1, so value ~= qty * price).
            current = holding.qty * cand.fav_price
        if current >= target:
            log(f"hold {cand.symbol}: ${current:,.2f} already at/above "
                f"target ${target:,.2f}")
            continue
        # Venue minimum quantity, expressed in dollars at the fav price.
        min_notional = max(cfg.min_order_usd, cand.min_qty * cand.fav_price)
        notional = min(target - current, cap)
        if current <= 0:
            notional = max(notional, min(min_notional, cap))
        if notional < min_notional:
            log(f"skip {cand.symbol}: top-up ${notional:,.2f} below "
                f"minimum order ${min_notional:,.2f}")
            continue
        plan.append((cand, round(notional, 2), current))
    return plan


def place_buy(cfg: Config, counter: Counter, cand: Candidate, notional: float) -> bool:
    order = {
        "client_order_id": counter.next_id(),
        "symbol": cand.symbol,
        "asset_class": "prediction",
        "side": "buy",
        "type": "market",
        "notional": f"{notional:.2f}",
        "time_in_force": "gtc",
    }
    log(f"order {json.dumps(order)}")
    try:
        response = http_json(f"{cfg.api_url}/v1/orders",
                             api_key=cfg.api_key, payload=order)
    except RuntimeError as exc:
        log(f"order refused/failed for {cand.symbol}: {exc}")
        return False
    log(f"response {cand.symbol}: {json.dumps(response)[:600]}")
    return True


def rebalance(cfg: Config, *, dry_run: bool) -> int:
    """One pass. Returns the number of orders placed (0 in dry-run)."""
    candidates: list[Candidate] = []
    equity = cfg.assumed_equity
    holdings: dict[str, Holding] = {}
    verified = False

    if cfg.api_key:
        try:
            instruments = fetch_instruments(cfg)
            wanted = {normalize_text(i.name) for i in instruments if i.name}
            gamma = fetch_gamma(
                cfg,
                stop_when=lambda ms: wanted <= {m.normalized for m in ms})
            candidates = select_candidates(cfg, instruments, gamma)
            equity = fetch_equity(cfg)
            holdings = fetch_holdings(cfg)
            verified = True
            # Never add a second side/market of an event already held.
            held_events = {i.event_id for i in instruments
                           if i.symbol in holdings
                           and holdings[i.symbol].qty > 0}
            kept = []
            for cand in candidates:
                if (cand.event_key in held_events
                        and holdings.get(cand.symbol) is None):
                    log(f"skip {cand.symbol}: another contract of event "
                        f"{cand.event_key} is already held")
                else:
                    kept.append(cand)
            candidates = kept
            log(f"{len(candidates)} candidate(s) selected from the venue "
                f"list; equity ${equity:,.2f}; "
                f"{len(holdings)} position(s) held")
        except RuntimeError as exc:
            if not dry_run:
                raise
            log(f"venue lookup failed ({exc}); dry-run falls back to the "
                f"unverified Polymarket-only preview")

    if not verified:
        # Keyless (or venue-unreachable) dry-run preview. Never ordered.
        gamma = fetch_gamma(
            cfg,
            stop_when=lambda ms: len(preview_candidates(cfg, ms))
            >= cfg.max_positions)
        candidates = preview_candidates(cfg, gamma)
        log(f"DRY-RUN (no venue check): assuming ${equity:,.2f} equity; "
            f"symbols below are derived from Polymarket slugs and "
            f"UNVERIFIED -- the venue lists only ~50 markets, so most "
            f"of these would not be orderable live")

    if not candidates:
        log("no favourite candidates matched the filters this pass")
        return 0

    plan = plan_orders(cfg, candidates, equity, holdings)
    target = target_notional(cfg, equity)
    for cand, notional, current in plan:
        verb = "would buy" if dry_run else "buy"
        log(f"{verb} ${notional:,.2f} of {cand.symbol} "
            f"({cand.side.upper()} fav {cand.fav_price:.3f}, "
            f"YES {cand.yes_price:.3f}, 24h vol ${cand.volume_24h:,.0f}, "
            f"ends {fmt_date(cand.ends_at)}, held ${current:,.2f} / "
            f"target ${target:,.2f}) -- {cand.question}")
    if dry_run:
        total = sum(n for _, n, _ in plan)
        log(f"DRY-RUN: {len(plan)} order(s) planned, none placed. "
            f"Total planned ${total:,.2f} ({total / equity:.1%} of equity)"
            + ("" if verified else " [UNVERIFIED preview]"))
        return 0

    counter = Counter(cfg.state_file, cfg.commit8)
    placed = sum(1 for cand, notional, _ in plan
                 if place_buy(cfg, counter, cand, notional))
    log(f"placed {placed}/{len(plan)} order(s)")
    return placed


def close_all(cfg: Config) -> int:
    """Sell every held prediction position (the only sell path in v1)."""
    holdings = fetch_holdings(cfg)
    counter = Counter(cfg.state_file, cfg.commit8)
    placed = 0
    for holding in holdings.values():
        if holding.qty <= 0 or ".POLYMARKET" not in holding.symbol:
            continue
        order = {
            "client_order_id": counter.next_id(),
            "symbol": holding.symbol,
            "asset_class": "prediction",
            "side": "sell",
            "type": "market",
            "qty": holding.qty_text,
            "time_in_force": "gtc",
        }
        log(f"order {json.dumps(order)}")
        try:
            response = http_json(f"{cfg.api_url}/v1/orders",
                                 api_key=cfg.api_key, payload=order)
        except RuntimeError as exc:
            log(f"close failed for {holding.symbol}: {exc}")
            continue
        log(f"response {holding.symbol}: {json.dumps(response)[:600]}")
        placed += 1
    log(f"close-all: {placed} sell order(s) placed")
    return placed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="print the plan, place no orders (no key needed)")
    mode.add_argument("--once", action="store_true",
                      help="one live rebalance pass, then exit")
    mode.add_argument("--close-all", action="store_true",
                      help="sell all held prediction positions, then exit")
    args = parser.parse_args(argv)

    cfg = Config.from_env()
    if args.dry_run:
        try:
            rebalance(cfg, dry_run=True)
        except RuntimeError as exc:
            log(f"dry-run could not fetch market data: {exc}")
            return 1
        return 0

    cfg.require_live()
    if args.close_all:
        close_all(cfg)
        return 0
    if args.once:
        rebalance(cfg, dry_run=False)
        return 0

    log(f"live loop: rebalance every {cfg.loop_sec}s, up to "
        f"{cfg.max_positions} positions at {cfg.target_frac:.2%} of equity "
        f"(min order ${cfg.min_order_usd:,.0f}), favourite price "
        f"{cfg.price_min:.2f}-{cfg.price_max:.2f}, prefer resolving "
        f"on/after {fmt_date(cfg.prefer_end_ts)}")
    while True:
        try:
            rebalance(cfg, dry_run=False)
        except Exception as exc:  # keep the loop alive through API hiccups
            log(f"pass failed, will retry next cycle: {exc}")
        time.sleep(cfg.loop_sec)


if __name__ == "__main__":
    raise SystemExit(main())
