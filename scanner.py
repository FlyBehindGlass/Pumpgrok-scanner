#!/usr/bin/env python3
"""Read-only Solana memecoin scanner. Screens public market data and opens GitHub issues. No keys and no trade execution."""

import datetime
import json
import os
import sys
import time
import traceback
import urllib.error
import urllib.request

SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
QUOTE_MINTS = {SOL_MINT, USDC_MINT}

# Known bad mints. Excluded before any pair or safety request.
BAD_MINTS = {
    "5mhfRUWhB3q2WVkjjRNqt2GjW2ehfjEQhG1gkfoApump",
    "24DAbYi94FaFHLHk4JQpD6oGpTRh1Gs6X3WBuRWQpump",
    "A5uLjxNRJEJeR7gUGYGJJePXkFC6Wijq7neJnh3s5AaL",
    "ACb7gZZvc73phDQfaLxUffHcdBymyiJsGCqioFQrpump",
    "h649hRTwuLGWh68BzEq8EZqburVdLoiX8ckRcV3pump",
    "4CxjZyMNoF1p6eXHXHv1TWpS2X47CuUmLwtGe18spump",
}

MIN_LIQ_USD = 25_000.0
MIN_VOL_1H_USD = 15_000.0
MIN_TXNS_1H = 100
MIN_AGE_H = 0.5
MAX_MCAP_USD = 60_000_000.0
MIN_H1_PCT = 3.0
MAX_H1_PCT = 80.0
MIN_M5_PCT = -3.0
MIN_H24_PCT = -40.0
MAX_H6_PCT = 400.0
MIN_BUY_RATIO = 0.95
MIN_AVG_TRADE_USD = 4.0
MAX_VOL_TO_LIQ = 25.0

MAX_TOP10_EX_LP_PCT = 25.0
MAX_EFFECTIVE_CONCENTRATION_PCT = 25.0
MAX_PRICE_IMPACT_PCT = 1.5
MAX_ROUND_TRIP_LOSS_PCT = 3.0
QUOTE_USD = 6.0
SOL_DECIMALS = 1_000_000_000

BATCH_SIZE = 30
HTTP_TIMEOUT_S = 20
USER_AGENT = "pumpgrok-scanner/1.0"

DEX_DISCOVERY_URLS = (
    "https://api.dexscreener.com/token-boosts/top/v1",
    "https://api.dexscreener.com/token-boosts/latest/v1",
    "https://api.dexscreener.com/token-profiles/latest/v1",
    "https://api.dexscreener.com/community-takeovers/latest/v1",
)
JUP_DISCOVERY_URLS = (
    "https://lite-api.jup.ag/tokens/v2/toptrending/1h?limit=100",
    "https://lite-api.jup.ag/tokens/v2/toptraded/1h?limit=100",
    "https://lite-api.jup.ag/tokens/v2/toporganicscore/1h?limit=100",
)
GECKO_DISCOVERY_URL = "https://api.geckoterminal.com/api/v2/networks/solana/trending_pools?page={page}"
DEX_PAIRS_URL = "https://api.dexscreener.com/tokens/v1/solana/{mints}"
RUGCHECK_URL = "https://api.rugcheck.xyz/v1/tokens/{mint}/report"
JUP_QUOTE_URL = (
    "https://lite-api.jup.ag/swap/v1/quote"
    "?inputMint={input_mint}&outputMint={output_mint}&amount={amount}&slippageBps=50"
)


def log(message):
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{now}] {message}", flush=True)


def fnum(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def valid_mint(value):
    if not isinstance(value, str):
        return False
    if not 32 <= len(value) <= 44:
        return False
    return value.isalnum()


def clean_text(value, limit=80):
    if value is None:
        return ""
    text = "".join(ch for ch in str(value) if ch.isprintable())
    text = " ".join(text.split())
    return text[:limit]


def fmt_usd(value):
    number = fnum(value)
    if number is None:
        return "n/a"
    sign = "-" if number < 0 else ""
    number = abs(number)
    if number >= 1:
        return f"{sign}${number:,.4f}"
    if number >= 0.0001:
        return f"{sign}${number:.6f}"
    return f"{sign}${number:.8g}"


def fmt_compact_usd(value):
    number = fnum(value)
    if number is None:
        return "n/a"
    sign = "-" if number < 0 else ""
    number = abs(number)
    if number >= 1_000_000_000:
        return f"{sign}${number / 1_000_000_000:.2f}B"
    if number >= 1_000_000:
        return f"{sign}${number / 1_000_000:.2f}M"
    if number >= 1_000:
        return f"{sign}${number / 1_000:.2f}k"
    return f"{sign}${number:.2f}"


def fmt_pct(value):
    number = fnum(value)
    if number is None:
        return "n/a"
    return f"{number:+.2f}%"


def request_json(url, method="GET", payload=None, headers=None, timeout=HTTP_TIMEOUT_S, retry=True):
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"

    attempts = 2 if retry and method == "GET" else 1
    delay = 1.0
    last_error = None
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            if not raw:
                return None
            return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:180].replace("\n", " ")
            except Exception:
                detail = ""
            last_error = RuntimeError(f"HTTP {exc.code} for {method} {url} {detail}".strip())
            retriable = exc.code == 429 or 500 <= exc.code <= 599
        except urllib.error.URLError as exc:
            last_error = RuntimeError(f"network error for {method} {url}: {exc.reason}")
            retriable = True
        except TimeoutError as exc:
            last_error = RuntimeError(f"timeout for {method} {url}: {exc}")
            retriable = True
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"invalid JSON from {method} {url}: {exc}") from exc

        if attempt + 1 < attempts and retriable:
            time.sleep(delay)
            delay *= 2
            continue
        break
    raise last_error


def add_mint(mints, value):
    if valid_mint(value):
        mints.add(value)


def discover_dexscreener(mints):
    found = 0
    for url in DEX_DISCOVERY_URLS:
        try:
            payload = request_json(url)
        except Exception as exc:
            log(f"dexscreener discovery failed: {exc}")
            continue
        rows = payload if isinstance(payload, list) else []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row.get("chainId") != "solana":
                continue
            before = len(mints)
            add_mint(mints, row.get("tokenAddress"))
            found += len(mints) - before
        time.sleep(0.1)
    log(f"dexscreener discovery added {found} solana mints")
    return found


def discover_jupiter(mints):
    found = 0
    for url in JUP_DISCOVERY_URLS:
        try:
            payload = request_json(url)
        except Exception as exc:
            log(f"jupiter discovery failed: {exc}")
            continue
        rows = payload if isinstance(payload, list) else []
        for row in rows:
            if not isinstance(row, dict):
                continue
            mcap = fnum(row.get("mcap"))
            if mcap is None or mcap > MAX_MCAP_USD:
                continue
            before = len(mints)
            add_mint(mints, row.get("id"))
            found += len(mints) - before
        time.sleep(0.1)
    log(f"jupiter discovery added {found} mints with mcap <= {MAX_MCAP_USD:.0f}")
    return found


def gecko_mint(token_id):
    if not isinstance(token_id, str) or not token_id.startswith("solana_"):
        return None
    return token_id.split("_", 1)[1]


def gecko_token_id(relationships, key):
    if not isinstance(relationships, dict):
        return None
    node = relationships.get(key)
    if not isinstance(node, dict):
        return None
    data = node.get("data")
    if not isinstance(data, dict):
        return None
    return data.get("id")


def discover_gecko(mints):
    found = 0
    for page in (1, 2, 3):
        url = GECKO_DISCOVERY_URL.format(page=page)
        try:
            payload = request_json(url)
        except Exception as exc:
            log(f"geckoterminal page {page} failed: {exc}")
            continue
        pools = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(pools, list):
            log(f"geckoterminal page {page} had no pool list")
            continue
        for pool in pools:
            if not isinstance(pool, dict):
                continue
            rel = pool.get("relationships")
            base_id = gecko_token_id(rel, "base_token")
            quote_id = gecko_token_id(rel, "quote_token")
            base = gecko_mint(base_id)
            quote = gecko_mint(quote_id)
            chosen = None
            if valid_mint(base) and base not in QUOTE_MINTS:
                chosen = base
            elif valid_mint(quote) and quote not in QUOTE_MINTS:
                chosen = quote
            if chosen is None:
                continue
            before = len(mints)
            mints.add(chosen)
            found += len(mints) - before
        time.sleep(0.15)
    log(f"geckoterminal discovery added {found} mints")
    return found


def discover_mints():
    mints = set()
    discover_dexscreener(mints)
    discover_jupiter(mints)
    discover_gecko(mints)
    removed_bad = len(mints & BAD_MINTS)
    mints -= BAD_MINTS
    mints -= QUOTE_MINTS
    log(f"discovery total {len(mints)} mints after exclusions ({removed_bad} known-bad removed)")
    return sorted(mints)


def liquidity_usd(pair):
    liquidity = pair.get("liquidity") if isinstance(pair, dict) else None
    if not isinstance(liquidity, dict):
        return None
    return fnum(liquidity.get("usd"))


def positive_amount(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.isdigit():
        number = int(value)
        return number if number > 0 else None
    return None


def pair_list(payload):
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict) and isinstance(payload.get("pairs"), list):
        return [row for row in payload["pairs"] if isinstance(row, dict)]
    return []


def fetch_sol_usd():
    url = DEX_PAIRS_URL.format(mints=SOL_MINT)
    try:
        payload = request_json(url)
    except Exception as exc:
        log(f"SOL/USD price fetch failed: {exc}")
        return None
    best_price = None
    best_liq = -1.0
    for pair in pair_list(payload):
        base = pair.get("baseToken") if isinstance(pair.get("baseToken"), dict) else {}
        quote = pair.get("quoteToken") if isinstance(pair.get("quoteToken"), dict) else {}
        if base.get("address") != SOL_MINT or quote.get("address") != USDC_MINT:
            continue
        price = fnum(pair.get("priceUsd"))
        liq = liquidity_usd(pair) or 0.0
        if price is None or price <= 0 or liq < best_liq:
            continue
        best_price = price
        best_liq = liq
    if best_price is None:
        log("SOL/USD price unavailable; Jupiter round-trip gate will fail closed")
    else:
        log(f"SOL/USD {best_price:.4f} from highest-liquidity SOL/USDC pair")
    return best_price


def fetch_pairs(mints):
    grouped = {}
    if not mints:
        return grouped
    for start in range(0, len(mints), BATCH_SIZE):
        batch = mints[start:start + BATCH_SIZE]
        url = DEX_PAIRS_URL.format(mints=",".join(batch))
        try:
            payload = request_json(url)
        except Exception as exc:
            log(f"pair batch {start // BATCH_SIZE + 1} failed: {exc}")
            time.sleep(0.2)
            continue
        for pair in pair_list(payload):
            base = pair.get("baseToken") if isinstance(pair.get("baseToken"), dict) else {}
            mint = base.get("address")
            if valid_mint(mint):
                grouped.setdefault(mint, []).append(pair)
        time.sleep(0.15)
    log(f"fetched pairs for {len(grouped)} mints in batches of {BATCH_SIZE}")
    return grouped


def best_quoted_pair(pairs, mint):
    best = None
    best_liq = -1.0
    for pair in pairs:
        base = pair.get("baseToken") if isinstance(pair.get("baseToken"), dict) else {}
        quote = pair.get("quoteToken") if isinstance(pair.get("quoteToken"), dict) else {}
        if base.get("address") != mint or quote.get("address") not in QUOTE_MINTS:
            continue
        liq = liquidity_usd(pair)
        if liq is None or liq <= best_liq:
            continue
        best = pair
        best_liq = liq
    return best


def txn_side(pair, window, side):
    txns = pair.get("txns")
    if not isinstance(txns, dict):
        return None
    bucket = txns.get(window)
    if not isinstance(bucket, dict):
        return None
    return fnum(bucket.get(side))


def screen_momentum(pair):
    """Return metrics when the pair clears the momentum and structure gates."""
    reasons = []
    liq = liquidity_usd(pair)
    volume = pair.get("volume") if isinstance(pair.get("volume"), dict) else {}
    change = pair.get("priceChange") if isinstance(pair.get("priceChange"), dict) else {}
    vol_1h = fnum(volume.get("h1"))
    m5 = fnum(change.get("m5"))
    h1 = fnum(change.get("h1"))
    h6 = fnum(change.get("h6"))
    h24 = fnum(change.get("h24"))
    buys = txn_side(pair, "h1", "buys")
    sells = txn_side(pair, "h1", "sells")
    mcap = fnum(pair.get("marketCap"))
    if mcap is None or mcap <= 0:
        mcap = fnum(pair.get("fdv"))
    created = fnum(pair.get("pairCreatedAt"))
    price = fnum(pair.get("priceUsd"))

    if liq is None or liq < MIN_LIQ_USD:
        reasons.append("liq")
    if vol_1h is None or vol_1h < MIN_VOL_1H_USD:
        reasons.append("vol1h")
    if buys is None or sells is None:
        reasons.append("txns1h")
        txns_1h = None
        buy_ratio = None
    else:
        txns_1h = buys + sells
        if txns_1h < MIN_TXNS_1H:
            reasons.append("txns1h")
        if sells == 0:
            buy_ratio = float("inf") if buys > 0 else 0.0
        else:
            buy_ratio = buys / sells
        if buy_ratio < MIN_BUY_RATIO:
            reasons.append("buy_ratio")
    if mcap is None or mcap <= 0 or mcap > MAX_MCAP_USD:
        reasons.append("mcap")
    if created is None or created <= 0:
        reasons.append("age")
        age_h = None
    else:
        created_ms = created * 1000.0 if created < 10 ** 12 else created
        age_h = (time.time() * 1000.0 - created_ms) / 3_600_000.0
        if age_h < MIN_AGE_H:
            reasons.append("age")
    if h1 is None or h1 < MIN_H1_PCT or h1 > MAX_H1_PCT:
        reasons.append("h1")
    if m5 is None or m5 < MIN_M5_PCT:
        reasons.append("m5")
    if h24 is None or h24 < MIN_H24_PCT:
        reasons.append("h24")
    if h6 is None or h6 > MAX_H6_PCT:
        reasons.append("h6")
    if price is None or price <= 0:
        reasons.append("price")
    avg_trade = None
    vol_to_liq = None
    if vol_1h is not None and txns_1h:
        avg_trade = vol_1h / txns_1h
        if avg_trade < MIN_AVG_TRADE_USD:
            reasons.append("avg_trade")
    elif "txns1h" not in reasons:
        reasons.append("avg_trade")
    if vol_1h is not None and liq:
        vol_to_liq = vol_1h / liq
        if vol_to_liq > MAX_VOL_TO_LIQ:
            reasons.append("vol_liq")
    elif "liq" not in reasons and "vol1h" not in reasons:
        reasons.append("vol_liq")

    metrics = {
        "liq": liq,
        "vol_1h": vol_1h,
        "txns_1h": txns_1h,
        "buys": buys,
        "sells": sells,
        "buy_ratio": buy_ratio,
        "mcap": mcap,
        "age_h": age_h,
        "m5": m5,
        "h1": h1,
        "h6": h6,
        "h24": h24,
        "price": price,
        "avg_trade": avg_trade,
        "vol_to_liq": vol_to_liq,
    }
    return metrics, reasons


def lp_related_addresses(report):
    addresses = set()
    markets = report.get("markets")
    if isinstance(markets, list):
        for market in markets:
            if not isinstance(market, dict):
                continue
            for key in ("liquidityA", "liquidityB", "pubkey"):
                value = market.get(key)
                if isinstance(value, str) and value:
                    addresses.add(value)
    known = report.get("knownAccounts")
    if isinstance(known, dict):
        for addr, meta in known.items():
            if isinstance(meta, dict) and str(meta.get("type") or "").upper() == "AMM":
                addresses.add(addr)
    return addresses


def top10_ex_lp_pct(report):
    holders = report.get("topHolders")
    if not isinstance(holders, list) or not holders:
        return None
    lp_addresses = lp_related_addresses(report)
    total = 0.0
    taken = 0
    for holder in holders:
        if not isinstance(holder, dict):
            continue
        address = holder.get("address")
        owner = holder.get("owner")
        if address in lp_addresses or owner in lp_addresses:
            continue
        pct = fnum(holder.get("pct"))
        if pct is None:
            return None
        total += pct
        taken += 1
        if taken >= 10:
            break
    if taken < 10:
        return None
    return total


def insider_networks_pct(report):
    networks = report.get("insiderNetworks")
    if networks is None:
        return 0.0
    if not isinstance(networks, list):
        return None
    supply = fnum((report.get("token") or {}).get("supply")) if isinstance(report.get("token"), dict) else None
    total = 0.0
    for network in networks:
        if not isinstance(network, dict):
            return None
        if network.get("pct") is not None:
            pct = fnum(network.get("pct"))
            if pct is None:
                return None
            total += pct
            continue
        holding = fnum(network.get("currentHolding"))
        if holding is None or supply is None or supply <= 0:
            return None
        total += holding / supply * 100.0
    return total


def authority_revoked(report, field):
    if not isinstance(report, dict) or field not in report or report.get(field) is not None:
        return False
    token = report.get("token")
    if not isinstance(token, dict) or field not in token:
        return False
    return token.get(field) is None


def danger_count(report):
    risks = report.get("risks")
    if not isinstance(risks, list):
        return None
    count = 0
    for risk in risks:
        if isinstance(risk, dict) and str(risk.get("level") or "").lower() == "danger":
            count += 1
    return count


def screen_rugcheck(mint):
    url = RUGCHECK_URL.format(mint=mint)
    try:
        report = request_json(url)
    except Exception as exc:
        log(f"rugcheck fail closed {mint}: {exc}")
        return None
    if not isinstance(report, dict):
        log(f"rugcheck fail closed {mint}: empty report")
        return None
    if not authority_revoked(report, "mintAuthority"):
        log(f"rugcheck reject {mint}: mintAuthority set")
        return None
    if not authority_revoked(report, "freezeAuthority"):
        log(f"rugcheck reject {mint}: freezeAuthority set")
        return None
    dangers = danger_count(report)
    if dangers is None:
        log(f"rugcheck fail closed {mint}: risks unavailable")
        return None
    if dangers != 0:
        log(f"rugcheck reject {mint}: {dangers} danger risk(s)")
        return None
    top10 = top10_ex_lp_pct(report)
    if top10 is None:
        log(f"rugcheck fail closed {mint}: top10 ex-LP unavailable")
        return None
    if top10 > MAX_TOP10_EX_LP_PCT:
        log(f"rugcheck reject {mint}: top10_ex_lp_pct {top10:.2f}")
        return None
    insider_pct = insider_networks_pct(report)
    if insider_pct is None:
        log(f"rugcheck fail closed {mint}: insider network pct unavailable")
        return None
    effective = top10 + insider_pct
    if effective > MAX_EFFECTIVE_CONCENTRATION_PCT:
        log(f"rugcheck reject {mint}: effective concentration {effective:.2f}")
        return None
    return {
        "score": report.get("score"),
        "score_normalised": report.get("score_normalised"),
        "top10_ex_lp_pct": top10,
        "insider_networks_pct": insider_pct,
        "effective_pct": effective,
    }


def quote_once(input_mint, output_mint, amount):
    url = JUP_QUOTE_URL.format(input_mint=input_mint, output_mint=output_mint, amount=amount)
    payload = request_json(url)
    if not isinstance(payload, dict):
        return None
    in_amount = positive_amount(payload.get("inAmount"))
    out_amount = positive_amount(payload.get("outAmount"))
    impact = fnum(payload.get("priceImpactPct"))
    if impact is None or in_amount is None or out_amount is None:
        return None
    return {"in_amount": in_amount, "out_amount": out_amount, "impact": impact}


def screen_jupiter(mint, sol_usd):
    if sol_usd is None or sol_usd <= 0:
        log(f"jupiter fail closed {mint}: SOL/USD unavailable")
        return None
    lamports = int((QUOTE_USD / sol_usd) * SOL_DECIMALS)
    if lamports <= 0:
        log(f"jupiter fail closed {mint}: quote size is zero")
        return None
    try:
        buy = quote_once(SOL_MINT, mint, lamports)
    except Exception as exc:
        log(f"jupiter fail closed {mint}: buy quote {exc}")
        return None
    if buy is None:
        log(f"jupiter fail closed {mint}: buy quote missing fields")
        return None
    if buy["impact"] > MAX_PRICE_IMPACT_PCT:
        log(f"jupiter reject {mint}: buy priceImpactPct {buy['impact']:.3f}")
        return None
    time.sleep(0.1)
    try:
        sell = quote_once(mint, SOL_MINT, buy["out_amount"])
    except Exception as exc:
        log(f"jupiter fail closed {mint}: sell quote {exc}")
        return None
    if sell is None:
        log(f"jupiter fail closed {mint}: sell quote missing fields")
        return None
    if sell["impact"] > MAX_PRICE_IMPACT_PCT:
        log(f"jupiter reject {mint}: sell priceImpactPct {sell['impact']:.3f}")
        return None
    loss_pct = (buy["in_amount"] - sell["out_amount"]) / buy["in_amount"] * 100.0
    if loss_pct > MAX_ROUND_TRIP_LOSS_PCT:
        log(f"jupiter reject {mint}: round-trip loss {loss_pct:.2f}%")
        return None
    return {
        "buy_impact": buy["impact"],
        "sell_impact": sell["impact"],
        "round_trip_loss_pct": loss_pct,
    }


def screen_candidates(mints_pairs, sol_usd):
    momentum = []
    reject_counts = {}
    quoted = 0
    for mint, pairs in mints_pairs:
        pair = best_quoted_pair(pairs, mint)
        if pair is None:
            continue
        quoted += 1
        metrics, reasons = screen_momentum(pair)
        if reasons:
            for reason in reasons:
                reject_counts[reason] = reject_counts.get(reason, 0) + 1
            continue
        base = pair.get("baseToken") if isinstance(pair.get("baseToken"), dict) else {}
        quote = pair.get("quoteToken") if isinstance(pair.get("quoteToken"), dict) else {}
        momentum.append({
            "mint": mint,
            "name": clean_text(base.get("name"), 60) or "unknown",
            "symbol": clean_text(base.get("symbol"), 20) or "UNKNOWN",
            "dex": clean_text(pair.get("dexId"), 40),
            "url": pair.get("url") if isinstance(pair.get("url"), str) else "",
            "quote_symbol": clean_text(quote.get("symbol"), 10),
            "metrics": metrics,
        })
    log(f"SOL/USDC pairs {quoted}; momentum rejects {reject_counts or '{}'}")
    log(f"momentum passed {len(momentum)}")

    cleared = []
    for token in momentum:
        mint = token["mint"]
        symbol = token["symbol"]
        metrics = token["metrics"]
        log(
            f"momentum {symbol} {mint} liq={metrics['liq']:.0f} "
            f"vol1h={metrics['vol_1h']:.0f} h1={metrics['h1']:+.1f}% mcap={metrics['mcap']:.0f}"
        )
        time.sleep(0.25)
        rug = screen_rugcheck(mint)
        if rug is None:
            continue
        time.sleep(0.1)
        quote = screen_jupiter(mint, sol_usd)
        if quote is None:
            continue
        token["rug"] = rug
        token["quote"] = quote
        cleared.append(token)
        log(
            f"clear {symbol} {mint} effective={rug['effective_pct']:.2f}% "
            f"round_trip={quote['round_trip_loss_pct']:.2f}%"
        )
    log(f"safety cleared {len(cleared)}")
    return cleared


def github_headers(token):
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }


def load_open_issue_text(repo, token):
    """Return concatenated open non-PR issue text, or None when the lookup is incomplete."""
    chunks = []
    page = 1
    while page <= 20:
        url = (
            f"https://api.github.com/repos/{repo}/issues"
            f"?state=open&per_page=100&page={page}"
        )
        try:
            payload = request_json(url, headers=github_headers(token))
        except Exception as exc:
            log(f"open issue lookup failed; opening nothing: {exc}")
            return None
        if not isinstance(payload, list):
            log("open issue lookup returned an unexpected payload; opening nothing")
            return None
        for issue in payload:
            if not isinstance(issue, dict) or "pull_request" in issue:
                continue
            title = issue.get("title") or ""
            body = issue.get("body") or ""
            chunks.append(f"{title}\n{body}")
        if len(payload) < 100:
            log(f"loaded {len(chunks)} open issues across {page} page(s)")
            return "\n".join(chunks)
        page += 1
    log("open issue lookup exceeded 20 pages; opening nothing")
    return None


def alert_title(token):
    metrics = token["metrics"]
    symbol = token["symbol"]
    if symbol.startswith("$"):
        symbol = symbol[1:] or "UNKNOWN"
    mint = token["mint"]
    lp_k = metrics["liq"] / 1000.0
    return (
        f"CLEAR: ${symbol} ({mint[:4]}...{mint[-4:]}) | "
        f"1h {metrics['h1']:+.1f}% | LP ${lp_k:.1f}k"
    )


def alert_body(token):
    metrics = token["metrics"]
    rug = token["rug"]
    quote = token["quote"]
    mint = token["mint"]
    price = metrics["price"]
    dex_url = token["url"] if token["url"].startswith("https://") else f"https://dexscreener.com/solana/{mint}"
    gmgn_url = f"https://gmgn.ai/sol/token/{mint}"
    score = rug["score"]
    score_text = "n/a" if score is None else str(score)
    normalised = rug["score_normalised"]
    if normalised is not None:
        score_text = f"{score_text} (normalised {normalised})"
    scanned_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    tp1_low = price * 1.25
    tp1_high = price * 1.35
    stop = price * 0.88
    lines = [
        f"## {token['name']} (${token['symbol']})",
        "",
        f"- Name: {token['name']}",
        f"- Symbol: {token['symbol']}",
        f"- Mint: `{mint}`",
        f"- GMGN: [{gmgn_url}]({gmgn_url})",
        f"- DexScreener: [{dex_url}]({dex_url})",
        "",
        "### Market",
        "",
        f"- Price: {fmt_usd(price)}",
        f"- Market cap: {fmt_compact_usd(metrics['mcap'])}",
        f"- Liquidity: {fmt_compact_usd(metrics['liq'])} ({token['quote_symbol'] or 'SOL/USDC'} pair)",
        (
            f"- Change: 5m {fmt_pct(metrics['m5'])} | 1h {fmt_pct(metrics['h1'])} | "
            f"6h {fmt_pct(metrics['h6'])} | 24h {fmt_pct(metrics['h24'])}"
        ),
        f"- Volume 1h: {fmt_compact_usd(metrics['vol_1h'])}",
        f"- Buys/sells 1h: {metrics['buys']:.0f} / {metrics['sells']:.0f}",
        f"- Age: {metrics['age_h']:.2f}h",
        "",
        "### Safety proof",
        "",
        f"- RugCheck score: {score_text}",
        "- Mint authority: revoked (None)",
        "- Freeze authority: revoked (None)",
        "- Danger risks: 0",
        (
            f"- Top 10 holders ex-LP: {rug['top10_ex_lp_pct']:.2f}% | "
            f"Insider networks: {rug['insider_networks_pct']:.2f}%"
        ),
        f"- Effective concentration: {rug['effective_pct']:.2f}%",
        f"- Jupiter $6 buy price impact: {quote['buy_impact']:.3f}%",
        f"- Jupiter $6 sell price impact: {quote['sell_impact']:.3f}%",
        f"- Jupiter $6 round-trip loss: {quote['round_trip_loss_pct']:.2f}%",
        "",
        "### $36 bankroll trade plan",
        "",
        "Screening note only. This issue does not sign, submit, or execute a swap.",
        "",
        "- Bankroll: $36",
        "- Size: $5-$7",
        f"- Entry price: {fmt_usd(price)}",
        f"- TP1: +25% to +35% ({fmt_usd(tp1_low)} to {fmt_usd(tp1_high)}), sell 50%",
        "- Trailing stop: after TP1, trail the remaining 50%",
        f"- Hard stop-loss: -12% ({fmt_usd(stop)})",
        "- Time stop: 45 minutes",
        "",
        f"Screened at {scanned_at}.",
    ]
    return "\n".join(lines)


def create_issue(repo, token, title, body):
    url = f"https://api.github.com/repos/{repo}/issues"
    payload = {
        "title": title,
        "body": body,
        "assignees": [os.environ["GITHUB_REPOSITORY"].split("/")[0]],
    }
    # Do not retry POST. A retry after a lost response would open a duplicate issue.
    return request_json(url, method="POST", payload=payload, headers=github_headers(token), retry=False)


def alert_cleared(cleared):
    if "GITHUB_TOKEN" not in os.environ or "GITHUB_REPOSITORY" not in os.environ:
        log("GitHub alerts skipped (GITHUB_TOKEN or GITHUB_REPOSITORY unset)")
        return 0
    token = os.environ["GITHUB_TOKEN"]
    repo = os.environ["GITHUB_REPOSITORY"]
    if not token or not repo or "/" not in repo:
        log("GitHub alerts skipped (GITHUB_TOKEN or GITHUB_REPOSITORY empty)")
        return 0
    if not cleared:
        log("no cleared tokens to alert")
        return 0

    existing = load_open_issue_text(repo, token)
    if existing is None:
        return 0

    opened = 0
    for token_info in cleared:
        mint = token_info["mint"]
        if mint in existing:
            log(f"skip existing issue for {mint}")
            continue
        title = alert_title(token_info)
        body = alert_body(token_info)
        try:
            created = create_issue(repo, token, title, body)
        except Exception as exc:
            log(f"issue create failed for {mint}: {exc}")
            continue
        number = created.get("number") if isinstance(created, dict) else None
        log(f"opened issue #{number} {title}")
        existing += f"\n{title}\n{body}"
        opened += 1
    log(f"opened {opened} issue(s)")
    return opened


def run_cycle():
    started = time.time()
    log("scan cycle start")
    mints = discover_mints()
    sol_usd = fetch_sol_usd()
    grouped = fetch_pairs(mints)
    ordered = [(mint, grouped.get(mint, [])) for mint in mints]
    cleared = screen_candidates(ordered, sol_usd)
    alert_cleared(cleared)
    elapsed = time.time() - started
    log(f"scan cycle done in {elapsed:.1f}s, cleared {len(cleared)}")


def main(argv):
    if "--once" not in argv:
        print("usage: python3 scanner.py --once", file=sys.stderr)
        return 2
    try:
        run_cycle()
    except Exception:
        traceback.print_exc()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
