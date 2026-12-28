#!/usr/bin/env python3
"""每日投資決策日報

執行流程：
  1. 載入 portfolio.json 與最近歷史
  2. yfinance → Yahoo chart API → stooq/FRED 三段式抓巨集、ETF、個股資料
  3. 量化評分（巨集、標的、決策矩陣）+ 本週財報暫停規則
  4. 輸出 HTML、寫入歷史 JSON、lastrun.txt
  5. 建立 Gmail 草稿（環境變數有設才寄）

規格文件：000_Agent/workflows/daily-invest.md
"""

import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import yfinance as yf

REPO_ROOT = Path(__file__).resolve().parent.parent
PORTFOLIO_FILE = REPO_ROOT / "000_Agent" / "memory" / "invest-portfolio.json"
HISTORY_DIR = REPO_ROOT / "000_Agent" / "memory" / "invest-history"
MACRO_CALENDAR_FILE = REPO_ROOT / "000_Agent" / "memory" / "macro-calendar.json"

ETF_LIST = [
    ("VWRA.L", "核心"),
    ("CNDX.L", "核心"),
    ("IWMO.L", "核心"),
    ("SMH", "衛星"),
    ("SOXX", "衛星"),
    ("AVGS.L", "衛星"),
    ("LQQ.PA", "進攻"),
]

# 觀察清單（不屬於三層配置，只列分數供參考）
WATCH_LIST = [
    ("NVDA", "個股"),
    ("TSM", "個股"),
    ("MSFT", "個股"),
    ("META", "個股"),
    ("AMZN", "個股"),
    ("2454.TW", "個股"),
    ("00631L.TW", "槓桿觀察"),
]

# 本週有財報 → 該股暫停加碼（只查美股，台股財報季另計）
EARNINGS_CHECK = ["NVDA", "TSM", "MSFT", "META", "AMZN"]

# 月度核心 DCA 週期（天）與核心三檔的分配比例（用來把建議金額換算成股數）
DCA_CYCLE_DAYS = 28
CORE_SPLIT = [("VWRA.L", 0.50), ("CNDX.L", 0.25), ("IWMO.L", 0.25)]
SAT_TRIGGER_SCORE = 70  # 衛星層加碼門檻分數

# 進攻層階梯進場：VIX 抓急殺、回檔幅度抓陰跌，任一滿足就開下一階。
# 只看 VIX 會整段錯過 2022 那種 S&P -25% 但 VIX 少有站上 35 的慢跌熊市。
AGG_BENCHMARK = "QQQ"          # 回檔基準（進攻層標的 LQQ.PA 是 2x 那斯達克，用原型指數量測才不會失真）
AGG_LADDER = [
    {"level": 1, "amount": 1250.0, "vix": 25.0, "drawdown": 15.0},
    {"level": 2, "amount": 1250.0, "vix": 32.0, "drawdown": 25.0},
    {"level": 3, "amount": 1250.0, "vix": 40.0, "drawdown": 35.0},
]

TZ = ZoneInfo("Asia/Taipei")

UA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
}


# ============= 資料抓取 =============

def clean(val):
    """NaN / inf / 非數字 → None。LSE/Euronext 最新一列常是 NaN，混進計算會把分數算錯。"""
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if np.isnan(f) or np.isinf(f):
        return None
    return f


def fetch_yf(ticker, period="1y"):
    try:
        hist = yf.Ticker(ticker).history(period=period, auto_adjust=True)
        if hist.empty:
            return None, None
        close = hist["Close"].dropna()
        if close.empty:
            return None, None
        return float(close.iloc[-1]), close
    except Exception as e:
        print(f"[yf fail] {ticker}: {e}", file=sys.stderr)
        return None, None


def fetch_chart_api(ticker, range_="1y"):
    """Yahoo chart API 直連，回 (即時價, 報價時間, 收盤序列, 計價幣別)。
    yfinance 的 history 對 LSE/Euronext 常延遲一天且帶 NaN，
    meta.regularMarketPrice 才是最新成交價。429 時退避重試一次。"""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
    params = {"range": range_, "interval": "1d"}
    for attempt in range(2):
        try:
            r = requests.get(url, params=params, headers=UA_HEADERS, timeout=15)
            if r.status_code == 429:
                time.sleep(5)
                continue
            if r.status_code != 200:
                return None, None, None, None
            res = r.json()["chart"]["result"][0]
            meta = res.get("meta", {})
            price = clean(meta.get("regularMarketPrice"))
            currency = meta.get("currency")
            market_time = meta.get("regularMarketTime")  # unix ts，判斷即時價屬於哪一天
            series = None
            try:
                ts = res["timestamp"]
                closes = res["indicators"]["quote"][0]["close"]
                s = pd.Series(closes, index=pd.to_datetime(ts, unit="s")).dropna()
                if not s.empty:
                    series = s
            except (KeyError, IndexError, TypeError):
                pass
            return price, market_time, series, currency
        except Exception as e:
            print(f"[chart api fail] {ticker}: {e}", file=sys.stderr)
            return None, None, None, None
    return None, None, None, None


def fetch_value_series(ticker, period="1y"):
    """巨集指標兩段式抓取：yfinance → Yahoo chart API，互補對方的洞。
    回 (最新值, 收盤序列)。降低被 Yahoo 限流時整個開天窗的機率。"""
    price, series = fetch_yf(ticker, period=period)
    if price is None or series is None:
        api_price, _, api_series, _ = fetch_chart_api(ticker, range_=period)
        if price is None:
            price = api_price
        if series is None:
            series = api_series
    return clean(price), series


def fetch_fred(series_id):
    """FRED 公開 CSV（免 API key），取最近一筆有效值。"""
    try:
        r = requests.get(
            "https://fred.stlouisfed.org/graph/fredgraph.csv",
            params={"id": series_id}, headers=UA_HEADERS, timeout=15,
        )
        if r.status_code != 200:
            return None
        for line in reversed(r.text.strip().split("\n")):
            parts = line.split(",")
            if len(parts) == 2:
                try:
                    return float(parts[1])
                except ValueError:
                    continue
        return None
    except Exception as e:
        print(f"[fred fail] {series_id}: {e}", file=sys.stderr)
        return None


def fetch_stooq(symbol):
    try:
        r = requests.get(
            f"https://stooq.com/q/d/l/?s={symbol}&i=d", timeout=15
        )
        if r.status_code != 200 or not r.text or "Brak danych" in r.text:
            return None
        lines = r.text.strip().split("\n")
        if len(lines) < 2:
            return None
        return float(lines[-1].split(",")[4])
    except Exception as e:
        print(f"[stooq fail] {symbol}: {e}", file=sys.stderr)
        return None


# ============= 技術指標 =============

def calc_rsi(series, period=14):
    if series is None or len(series) < period + 1:
        return None
    delta = series.diff()
    up = delta.clip(lower=0)
    down = -delta.clip(upper=0)
    ma_up = up.ewm(alpha=1 / period, adjust=False).mean()
    ma_down = down.ewm(alpha=1 / period, adjust=False).mean()
    rs = ma_up / ma_down
    rsi = 100 - (100 / (1 + rs))
    val = rsi.iloc[-1]
    return None if pd.isna(val) else float(val)


def percentile_1y(current, series):
    if current is None or series is None:
        return None
    arr = series.dropna().values
    if len(arr) == 0:
        return None
    return float((arr <= current).sum() / len(arr) * 100)


def analyze_ticker(ticker, layer):
    """單一標的完整分析。抓取順序：yfinance history → Yahoo chart API。
    即時價以 chart API 的 regularMarketPrice 優先（LSE 收盤 yfinance 會延遲一天）。
    全部失敗回 None。"""
    price, series = fetch_yf(ticker)
    api_price, market_time, api_series, currency = fetch_chart_api(ticker)
    if series is None:
        series = api_series
    if api_price is not None:
        price = api_price
    price = clean(price)
    if price is None and series is not None:
        price = clean(series.iloc[-1])
    if price is None:
        return None

    # 今日漲跌：判斷即時價屬於序列最後一天（前收 = 倒數第二筆）
    # 還是更新的一天（前收 = 最後一筆）
    change_pct = None
    if series is not None and len(series) >= 2:
        prev = float(series.iloc[-2])
        if market_time is not None:
            try:
                api_date = datetime.fromtimestamp(market_time, tz=ZoneInfo("UTC")).date()
                if api_date > series.index[-1].date():
                    prev = float(series.iloc[-1])
            except (TypeError, ValueError, OSError):
                pass
        if prev > 0:
            change_pct = (price / prev - 1) * 100

    dist_high_pct = None
    if series is not None and len(series) > 0:
        high_52w = clean(max(float(series.max()), price))
        if high_52w:
            dist_high_pct = (high_52w - price) / high_52w * 100

    rsi = clean(calc_rsi(series))
    pct_1y = percentile_1y(price, series)
    return {
        "ticker": ticker, "layer": layer, "price": price,
        "currency": currency or "USD",
        "change_pct": clean(change_pct), "dist_high_pct": clean(dist_high_pct),
        "rsi": rsi, "pct_1y": pct_1y,
        "score": ticker_score(clean(dist_high_pct), rsi), "note": "",
    }


def upcoming_earnings(tickers, today, days_ahead=7):
    """查未來 N 天內有財報的標的，回 {ticker: date}。查不到就略過（不阻塞日報）。"""
    result = {}
    for t in tickers:
        try:
            cal = yf.Ticker(t).calendar
            dates = cal.get("Earnings Date") if isinstance(cal, dict) else None
            if not dates:
                continue
            for d in dates if isinstance(dates, (list, tuple)) else [dates]:
                d = d.date() if hasattr(d, "date") else d
                if today <= d <= today + timedelta(days=days_ahead):
                    result[t] = d
                    break
        except Exception as e:
            print(f"[earnings fail] {t}: {e}", file=sys.stderr)
    return result


def load_macro_events(today, days_ahead=14):
    """讀 macro-calendar.json，回未來 days_ahead 天內的總經事件（含天數差）。
    回 None 代表檔案缺/壞（與「無事件」的空 list 區分）。"""
    if not MACRO_CALENDAR_FILE.exists():
        return None
    try:
        data = json.loads(MACRO_CALENDAR_FILE.read_text())
    except Exception as e:
        print(f"[macro calendar fail] {e}", file=sys.stderr)
        return None
    events = []
    for e in data.get("events", []):
        try:
            d = datetime.strptime(e["date"], "%Y-%m-%d").date()
        except (KeyError, ValueError):
            continue
        delta = (d - today).days
        if 0 <= delta <= days_ahead:
            events.append({
                "date": e["date"], "name": e.get("name", ""),
                "importance": e.get("importance", "medium"), "days": delta,
            })
    events.sort(key=lambda x: x["date"])
    return events


# ============= 計分 =============

def macro_score(vix, y10_change_bps, inverted, dxy_change_pct):
    score = 50
    if vix is not None:
        if vix < 13:
            score -= 10
        elif vix < 18:
            score += 5
        elif vix < 25:
            score += 10
        elif vix < 35:
            score += 20
        else:
            score += 30
    if y10_change_bps is not None:
        if y10_change_bps > 10:
            score -= 5
        elif y10_change_bps < -10:
            score += 5
    if inverted:
        score -= 5
    if dxy_change_pct is not None and dxy_change_pct > 0.5:
        score -= 3
    return score


def ticker_score(dist_high_pct, rsi):
    score = 50
    if dist_high_pct is not None:
        if dist_high_pct < 5:
            score -= 5
        elif dist_high_pct < 15:
            score += 0
        elif dist_high_pct < 25:
            score += 10
        else:
            score += 20
    if rsi is not None:
        if rsi < 30:
            score += 15
        elif rsi < 50:
            score += 5
        elif rsi < 70:
            score += 0
        else:
            score -= 10
    return score


DECISION_MATRIX = [
    (80, 101, "🟢 歷史機會", "DCA + 重倉 $3,000-5,000", "積極加分數>60 標的 $1,000-1,500", "可動 $1,000-1,500"),
    (65, 80,  "🟢 訊號偏多", "DCA $2,300 + 加 $1,000",   "加分數>60 標的 $500-1,000",       "暫不動"),
    (50, 65,  "🟡 中性偏多", "維持月 DCA $2,300",        "觀望，只挑分數>70 加 $500",       "暫不動"),
    (35, 50,  "🟡 中性",     "維持月 DCA $2,300",        "暫停加碼",                       "暫不動"),
    (20, 35,  "🟠 偏空",     "DCA 減半 $1,150",          "暫停",                           "暫不動"),
    (0,  20,  "🔴 風險高",   "暫停 DCA",                 "暫停",                           "暫不動"),
]


def aggressive_ladder(agg_deployed, vix, bench_dd):
    """進攻層階梯進場判斷。

    已開幾階直接從進攻層「已投入金額」推回，不另外存狀態——這樣 Barney
    在 portfolio.json 補一筆成交，階數就自動跟著走，不會有兩份真相打架。

    回傳 dict：done（三階開完）、level、amount（補滿本階還差多少）、
    triggered、reason（觸發原因或還差多少）。
    """
    cum = 0.0
    tranche = None
    for t in AGG_LADDER:
        cum += t["amount"]
        if agg_deployed < cum - 1.0:   # 容忍 1 美元零頭，避免浮點數卡在同一階
            tranche = t
            break
    if tranche is None:
        return {"done": True, "level": None, "amount": 0.0,
                "triggered": False, "reason": "三階已全部開完"}

    vix_hit = vix is not None and vix >= tranche["vix"]
    dd_hit = bench_dd is not None and bench_dd >= tranche["drawdown"]

    if vix_hit or dd_hit:
        hits = []
        if vix_hit:
            hits.append(f"VIX {vix:.1f} ≥ {tranche['vix']:.0f}")
        if dd_hit:
            hits.append(f"{AGG_BENCHMARK} 回檔 {bench_dd:.1f}% ≥ {tranche['drawdown']:.0f}%")
        reason = "、".join(hits)
    else:
        gaps = []
        if vix is not None:
            gaps.append(f"VIX {vix:.1f}（需 ≥{tranche['vix']:.0f}，差 {tranche['vix'] - vix:.1f}）")
        else:
            gaps.append("VIX 資料暫缺")
        if bench_dd is not None:
            gaps.append(f"{AGG_BENCHMARK} 回檔 {bench_dd:.1f}%"
                        f"（需 ≥{tranche['drawdown']:.0f}%，差 {tranche['drawdown'] - bench_dd:.1f}%）")
        else:
            gaps.append(f"{AGG_BENCHMARK} 資料暫缺")
        reason = "｜".join(gaps)

    return {
        "done": False,
        "level": tranche["level"],
        "amount": round(min(tranche["amount"], cum - agg_deployed), 2),
        "triggered": bool(vix_hit or dd_hit),
        "reason": reason,
    }


def decide(env_score):
    s = max(0, min(env_score, 100))
    for lo, hi, label, core, sat, agg in DECISION_MATRIX:
        if lo <= s < hi:
            return label, core, sat, agg
    return DECISION_MATRIX[-1][2:]


# ============= HTML 模板 =============

def fmt(val, spec=".2f", fallback="—"):
    if val is None or (isinstance(val, float) and (np.isnan(val) or np.isinf(val))):
        return fallback
    return format(val, spec)


def ticker_rows(results):
    rows = ""
    for r in results:
        rows += (
            f"<tr><td>{r['ticker']}</td><td>{r['layer']}</td>"
            f"<td>{fmt(r['price'])}</td>"
            f"<td>{fmt(r['change_pct'], '+.2f')}%</td>"
            f"<td>{fmt(r['dist_high_pct'], '.1f')}%</td>"
            f"<td>{fmt(r['rsi'], '.1f')}</td>"
            f"<td>{fmt(r['pct_1y'], '.0f')}</td>"
            f"<td><b>{r['score']}</b></td>"
            f"<td>{r['note']}</td></tr>"
        )
    return rows


# ============= 持倉損益 =============

def fetch_fx_to_usd(currency):
    """非美元計價標的 → 換算成美元的匯率。USD 回 1.0，抓不到回 None。
    LQQ.PA 這種歐元計價的標的若不換算，市值會被當成美元直接加總，損益整個虛胖。"""
    if not currency or currency == "USD":
        return 1.0
    if currency == "GBp":  # LSE 部分標的以便士報價
        base, _ = fetch_yf("GBPUSD=X", period="5d")
        if base is None:
            base, _, _, _ = fetch_chart_api("GBPUSD=X", range_="5d")
        base = clean(base)
        return base / 100 if base else None
    pair = f"{currency}USD=X"
    price, _ = fetch_yf(pair, period="5d")
    if price is None:
        price, _, _, _ = fetch_chart_api(pair, range_="5d")
    return clean(price)


def derive_deployed(portfolio):
    """已部署金額一律從 trades 現算（含手續費）。
    JSON 裡的 deployed/remaining 只是快照，手動維護遲早跟交易紀錄對不上。"""
    total = 0.0
    for layer in portfolio["layers"].values():
        d = sum(t["amount"] + t.get("fee", 0.0) for t in layer.get("trades", []))
        layer["deployed"] = round(d, 2)
        layer["remaining"] = round(layer["target"] - d, 2)
        total += d
    portfolio["deployed"] = round(total, 2)
    portfolio["remaining"] = round(portfolio["total_capital"] - total, 2)
    return portfolio


def aggregate_holdings(portfolio):
    """把各層的 trades 依 ticker 彙總：總股數、總成本（含費）、平均成本、台幣成本。
    台幣成本用「各筆成交日當時的匯率」累加，不能拿今天的匯率回頭乘總額。"""
    holdings = {}
    for layer_key, layer in portfolio["layers"].items():
        for t in layer.get("trades", []):
            h = holdings.setdefault(t["ticker"], {
                "layer": layer_key, "shares": 0.0, "cost": 0.0,
                "fee": 0.0, "twd_cost": 0.0, "twd_known": True,
            })
            fee = t.get("fee", 0.0)
            cost = t["amount"] + fee
            h["shares"] += t["shares"]
            h["cost"] += cost
            h["fee"] += fee
            fx = t.get("fx_rate")
            if fx:
                h["twd_cost"] += cost * fx
            else:
                h["twd_known"] = False  # 缺當日匯率就不報台幣，寧可留白也不給錯的
    for h in holdings.values():
        h["avg_cost"] = h["cost"] / h["shares"] if h["shares"] else None
    return holdings


def build_pnl(portfolio, price_lookup, ccy_lookup, twd):
    """以當日現價計算每檔與總計的未實現損益。
    美元帳與台幣帳分開算：台幣帳用各筆成交日匯率當成本，才看得到匯率的影響。"""
    holdings = aggregate_holdings(portfolio)
    fx_cache, positions = {}, []
    total_cost = total_mv = total_fee = twd_cost = 0.0
    mv_known = twd_known = True
    for ticker, h in sorted(holdings.items()):
        price = price_lookup.get(ticker)
        ccy = ccy_lookup.get(ticker) or "USD"
        total_cost += h["cost"]
        total_fee += h["fee"]
        twd_cost += h["twd_cost"]
        twd_known = twd_known and h["twd_known"]
        if ccy not in fx_cache:
            fx_cache[ccy] = fetch_fx_to_usd(ccy)
        fx = fx_cache[ccy]
        if price is not None and fx is not None:
            mv = h["shares"] * price * fx
            total_mv += mv
            pnl = mv - h["cost"]
            ret = pnl / h["cost"] if h["cost"] else None
        else:
            mv = pnl = ret = None
            mv_known = False
        positions.append({
            "ticker": ticker, "shares": h["shares"], "avg_cost": h["avg_cost"],
            "price": price, "ccy": ccy, "mv": mv, "pnl": pnl, "ret": ret,
        })
    total_pnl = (total_mv - total_cost) if mv_known else None
    total_ret = (total_pnl / total_cost) if (mv_known and total_cost) else None

    # ===== 台幣帳 =====
    twd_view = None
    if mv_known and twd_known and twd and twd_cost:
        twd_mv = total_mv * twd
        twd_pnl = twd_mv - twd_cost
        avg_fx = twd_cost / total_cost if total_cost else None
        twd_view = {
            "cost": twd_cost, "mv": twd_mv, "pnl": twd_pnl,
            "ret": twd_pnl / twd_cost, "avg_fx": avg_fx,
            "fx_impact": (twd / avg_fx - 1) if avg_fx else None,
        }
    return {
        "positions": positions, "total_cost": total_cost, "total_fee": total_fee,
        "total_mv": total_mv if mv_known else None,
        "total_pnl": total_pnl, "total_ret": total_ret,
        "twd": twd, "twd_view": twd_view,
    }


def pnl_table_html(pnl):
    def color(v):
        return "#1a7f37" if (v is not None and v >= 0) else "#cf222e"
    rows = ""
    for p in pnl["positions"]:
        c = color(p["ret"])
        ret_str = f"{p['ret']*100:+.1f}%" if p["ret"] is not None else "—"
        ccy_tag = "" if p["ccy"] == "USD" else f" <span style='color:#888;font-size:11px;'>{p['ccy']}</span>"
        rows += (
            f"<tr><td>{p['ticker']}</td>"
            f"<td>{fmt(p['shares'], '.2f')}</td>"
            f"<td>{fmt(p['avg_cost'])}</td>"
            f"<td>{fmt(p['price'])}{ccy_tag}</td>"
            f"<td>{fmt(p['mv'], ',.0f')}</td>"
            f"<td style='color:{c};'>{fmt(p['pnl'], '+,.0f')}</td>"
            f"<td style='color:{c};'>{ret_str}</td></tr>"
        )
    tp, tr = pnl["total_pnl"], pnl["total_ret"]
    tc = color(tp)
    rows += (
        f"<tr style='background:#f5f5f5;font-weight:bold;'>"
        f"<td>合計 (USD)</td><td></td><td></td><td></td>"
        f"<td>{fmt(pnl['total_mv'], ',.0f')}</td>"
        f"<td style='color:{tc};'>{fmt(tp, '+,.0f')}</td>"
        f"<td style='color:{tc};'>{f'{tr*100:+.1f}%' if tr is not None else '—'}</td></tr>"
    )
    tv = pnl["twd_view"]
    if tv:
        vc = color(tv["pnl"])
        rows += (
            f"<tr style='background:#fafafa;'>"
            f"<td colspan='4' style='font-weight:bold;'>合計 (TWD)"
            f"<span style='font-weight:normal;color:#888;font-size:11px;'>"
            f"　成本以各筆成交日匯率計</span></td>"
            f"<td>{fmt(tv['mv'], ',.0f')}</td>"
            f"<td style='color:{vc};'>{fmt(tv['pnl'], '+,.0f')}</td>"
            f"<td style='color:{vc};'>{tv['ret']*100:+.1f}%</td></tr>"
        )
    return rows


def pnl_note_html(pnl):
    """損益表下方的補充：匯率影響、手續費是否已填。"""
    notes = []
    tv = pnl["twd_view"]
    if tv and tv["fx_impact"] is not None:
        imp = tv["fx_impact"] * 100
        word = "匯兌貢獻" if imp >= 0 else "匯兌侵蝕"
        notes.append(
            f"平均換匯成本 {tv['avg_fx']:.3f}／今日 {pnl['twd']:.3f}，"
            f"{word} {abs(imp):.2f}%（美元帳 {pnl['total_ret']*100:+.1f}% → "
            f"台幣帳 {tv['ret']*100:+.1f}%）"
        )
    elif pnl["twd_view"] is None and pnl["total_mv"] is not None:
        notes.append("部分交易缺 fx_rate，台幣帳暫不計算")
    if pnl["total_fee"] == 0:
        notes.append("手續費尚未填入（trades 的 fee 欄位），實際報酬會再低一些")
    else:
        notes.append(f"成本已含手續費 ${pnl['total_fee']:,.2f}")
    return "".join(
        f"<p style='margin:4px 0;font-size:12px;color:#666;'>※ {n}</p>" for n in notes)


# ============= 今日行動 =============

def parse_amount(action_str):
    """從決策字串抓出第一個 $金額。"""
    m = re.search(r"\$([\d,]+)", action_str or "")
    return float(m.group(1).replace(",", "")) if m else None


def last_trade_date(portfolio, layer_key):
    dates = [t["date"] for t in portfolio["layers"][layer_key].get("trades", [])]
    return max(dates) if dates else None


def build_action_html(ctx):
    """把「今天到底要不要動、動多少、在等什麼」講成人話。"""
    # --- 核心層：月度 DCA 時機 ---
    if ctx.get("core_done"):
        core = "✅ <b>核心層：已買滿，不動 $0</b>"
    elif ctx["core_due"]:
        plan = "、".join(
            (f"{c['ticker']} ≈{c['shares']:.2f} 股（${c['amount']:,.0f}）"
             if c["shares"] is not None else f"{c['ticker']}（現價暫缺）")
            for c in ctx["core_plan"])
        core = (f"🟢 <b>核心層：今天可執行本月 DCA ≈ ${ctx['dca_amount']:,.0f}</b><br>"
                f"&nbsp;&nbsp;建議分配：{plan}")
        if ctx["days_since_core"] is not None:
            core += (f"<br>&nbsp;&nbsp;<span style='color:#888;'>"
                     f"（距上次核心買入 {ctx['days_since_core']} 天）</span>")
    else:
        left = DCA_CYCLE_DAYS - ctx["days_since_core"]
        core = (f"⏸️ <b>核心層：今天不需動</b>　本月 DCA 已於 {ctx['last_core']} 執行"
                f"（{ctx['days_since_core']} 天前），下次約 {left} 天後")

    # --- 衛星層：距觸發點 ---
    sb = ctx["sat_best"]
    if sb and sb["score"] is not None:
        if sb["score"] >= SAT_TRIGGER_SCORE:
            sat = (f"🟢 <b>衛星層：{sb['ticker']} 分數 {sb['score']} 已達標</b>"
                   f"（≥{SAT_TRIGGER_SCORE}），可加碼 $500–1,000")
        else:
            sat = (f"⏸️ <b>衛星層：在等訊號</b>　最高分 {sb['ticker']}（{sb['score']}），"
                   f"需 ≥{SAT_TRIGGER_SCORE}，<b>還差 {SAT_TRIGGER_SCORE - sb['score']} 分</b>")
    else:
        sat = "⏸️ 衛星層：資料暫缺"

    # --- 進攻層：階梯進場 ---
    a = ctx["agg"]
    if a["done"]:
        agg = "✅ <b>進攻層：三階已全部開完</b>"
    elif a["triggered"]:
        agg = (f"🟢 <b>進攻層：第 {a['level']} 階觸發</b>（{a['reason']}），"
               f"建議投入 <b>${a['amount']:,.0f}</b>")
    else:
        agg = (f"⏸️ <b>進攻層：在等第 {a['level']} 階</b>（${a['amount']:,.0f}）　"
               f"{a['reason']}")

    return core + "<br><br>" + sat + "<br>" + agg


def build_html(ctx):
    rows = ticker_rows(ctx["etf_results"])
    watch_rows = ticker_rows(ctx["watch_results"])
    pnl_rows = pnl_table_html(ctx["pnl"])
    pnl_notes = pnl_note_html(ctx["pnl"])
    action_html = build_action_html(ctx)

    # 總經事件（官方行事曆）
    macro = ctx["macro_events"]
    if macro is None:
        events_html = "<li style='color:#888;'>⚠️ 總經行事曆檔案缺失（macro-calendar.json）</li>"
    elif not macro:
        events_html = "<li>未來 14 天無重大總經數據</li>"
    else:
        events_html = ""
        for e in macro:
            when = ("今天" if e["days"] == 0
                    else "明天" if e["days"] == 1
                    else f"{e['days']} 天後")
            star = "🔴" if e["importance"] == "high" else "🟡"
            events_html += f"<li>{star} {e['date']}（{when}）：{e['name']}</li>"
    # 個股財報
    if ctx["earnings_map"]:
        events_html += "".join(
            f"<li>📊 {d}：<b>{t}</b> 財報（該股本週暫停加碼）</li>"
            for t, d in sorted(ctx["earnings_map"].items(), key=lambda x: x[1])
        )
    else:
        events_html += "<li style='color:#888;'>觀察清單個股未來 7 天無財報</li>"

    failures_html = (
        "".join(f"<li>{f}</li>" for f in ctx["failures"])
        if ctx["failures"]
        else "<li>無</li>"
    )

    return f"""<h2>📊 {ctx['today']} 投資決策日報</h2>

<div style="background:#fff3cd;padding:14px;border-left:5px solid #ff9800;margin-bottom:12px;">
  <h3 style="margin-top:0;">🎯 今日行動　<span style="font-weight:normal;font-size:14px;color:#555;">環境分數 {ctx['env_score']}/100 · {ctx['label']}</span></h3>
  <p style="margin:6px 0;line-height:1.7;">{action_html}</p>
</div>

<div style="background:#e8f5e9;padding:12px;border-left:4px solid #4caf50;margin-bottom:10px;">
  <h3 style="margin-top:0;">📊 持倉損益<span style="font-weight:normal;font-size:13px;color:#666;">（市值以當日現價計，未實現）</span></h3>
  <table border="1" cellpadding="6" style="border-collapse:collapse;background:#fff;">
    <tr style="background:#f5f5f5;"><th>標的</th><th>股數</th><th>平均成本</th><th>現價</th><th>市值</th><th>損益</th><th>報酬率</th></tr>
    {pnl_rows}
  </table>
  {pnl_notes}
</div>

<div style="background:#f0f7ff;padding:12px;border-left:4px solid #2196f3;">
  <h3>💼 部位進度</h3>
  <p><strong>已部署</strong>：USD ${ctx['deployed']:,.2f} / ${ctx['total_capital']:,} ({ctx['actual_progress']*100:.1f}%)</p>
  <p><strong>剩餘彈藥</strong>：USD ${ctx['remaining']:,.2f}</p>
  <p><strong>三層分布</strong>：核心 ${ctx['core_deployed']:,.0f} / ${ctx['core_target']:,}｜衛星 ${ctx['sat_deployed']:,.0f} / ${ctx['sat_target']:,}｜進攻 ${ctx['agg_deployed']:,.0f} / ${ctx['agg_target']:,}</p>
  <p><strong>時程</strong>：已過 {ctx['days_elapsed']} 天，理論進度 {ctx['theoretical_progress']*100:.1f}%，{ctx['progress_note']}</p>
  <div style="background:#ddd;height:20px;border-radius:10px;overflow:hidden;">
    <div style="background:#2196f3;width:{ctx['actual_progress']*100:.1f}%;height:100%;"></div>
  </div>
</div>

<h3>🌐 巨集環境</h3>
<table border="1" cellpadding="6" style="border-collapse:collapse;">
  <tr style="background:#f5f5f5;"><th>指標</th><th>當前</th><th>1Y 百分位</th><th>備註</th></tr>
  <tr><td>VIX</td><td>{fmt(ctx['vix'])}</td><td>{fmt(ctx['vix_pct'], '.0f')}</td><td>{ctx['vix_note']}</td></tr>
  <tr><td>10Y 美債</td><td>{fmt(ctx['y10'])}%</td><td>{fmt(ctx['y10_pct'], '.0f')}</td><td>日變動 {fmt(ctx['y10_change_bps'], '+.1f')} bps</td></tr>
  <tr><td>2Y 美債</td><td>{fmt(ctx['y2'])}%</td><td>—</td><td>{'⚠️ 殖利率倒掛' if ctx['inverted'] else '未倒掛'}</td></tr>
  <tr><td>DXY</td><td>{fmt(ctx['dxy'])}</td><td>{fmt(ctx['dxy_pct'], '.0f')}</td><td>日變動 {fmt(ctx['dxy_change_pct'], '+.2f')}%</td></tr>
  <tr><td>USD/TWD</td><td>{fmt(ctx['twd'])}</td><td>—</td><td>—</td></tr>
</table>

<h3>📈 ETF 快檢（依分數排序）</h3>
<table border="1" cellpadding="6" style="border-collapse:collapse;">
  <tr style="background:#f5f5f5;">
    <th>標的</th><th>層</th><th>價格</th><th>今日</th><th>距 52W 高</th><th>RSI</th><th>1Y 百分位</th><th>分數</th><th>備註</th>
  </tr>
  {rows}
</table>

<h3>👀 個股觀察清單（依分數排序，不屬於三層配置）</h3>
<table border="1" cellpadding="6" style="border-collapse:collapse;">
  <tr style="background:#f5f5f5;">
    <th>標的</th><th>類別</th><th>價格</th><th>今日</th><th>距 52W 高</th><th>RSI</th><th>1Y 百分位</th><th>分數</th><th>備註</th>
  </tr>
  {watch_rows}
</table>

<h3>📅 近期關鍵事件（未來 14 天）</h3>
<ul>{events_html}</ul>

<h3>🔄 與昨日比較</h3>
<p>{ctx['signal_change'] or '無歷史資料可比較'}</p>

<h3>⚠️ 資料抓取失敗清單</h3>
<ul>{failures_html}</ul>

<hr>
<p style="color:#888;font-size:12px;">
  以上為資訊整理與量化框架輸出，非投資建議。最終決策請自行判斷。<br>
  📝 實際下單後請編輯 000_Agent/memory/invest-portfolio.json 並 commit。
</p>
"""


# ============= 主流程 =============

def main():
    today = datetime.now(TZ).date()
    today_str = today.strftime("%Y-%m-%d")
    print(f"[start] {today_str}")

    if not PORTFOLIO_FILE.exists():
        print(f"portfolio file missing: {PORTFOLIO_FILE}", file=sys.stderr)
        sys.exit(1)
    portfolio = derive_deployed(json.loads(PORTFOLIO_FILE.read_text()))

    start_date = datetime.strptime(portfolio["start_date"], "%Y-%m-%d").date()
    days_elapsed = (today - start_date).days
    theoretical_progress = min(days_elapsed / 180, 1.0) if days_elapsed > 0 else 0.0
    actual_progress = portfolio["deployed"] / portfolio["total_capital"]

    failures = []

    # ===== VIX =====
    vix, vix_series = fetch_value_series("^VIX")
    if vix is None:
        failures.append("VIX")
    vix_pct = percentile_1y(vix, vix_series)
    if vix is None:
        vix_note = "資料抓取失敗"
    elif vix < 13:
        vix_note = "過度自滿"
    elif vix < 18:
        vix_note = "正常"
    elif vix < 25:
        vix_note = "⚠️ 警戒區（買點起點）"
    elif vix < 35:
        vix_note = "🔥 恐慌區（買點區）"
    else:
        vix_note = "🚨 極端恐慌（歷史機會）"

    # ===== 10Y 殖利率 =====
    # ^TNX 有時回 43.8（=4.38%×10）有時回 4.38，price 與 series 各自依大小正規化，
    # 避免兩段式抓取時來源不同造成單位不一致。
    y10, y10_series = fetch_value_series("^TNX")
    if y10 is not None and y10 > 20:
        y10 = y10 / 10
    if y10_series is not None and len(y10_series) and float(y10_series.iloc[-1]) > 20:
        y10_series = y10_series / 10
    y10_change_bps = None
    if y10_series is not None and len(y10_series) >= 2:
        y10_change_bps = float((y10_series.iloc[-1] - y10_series.iloc[-2]) * 100)
    y10_pct = percentile_1y(y10, y10_series)
    if y10 is None:
        failures.append("10Y yield")

    # ===== 2Y 殖利率（Yahoo 2YY=F 期貨 → stooq → FRED）=====
    y2, _, _, _ = fetch_chart_api("2YY=F", range_="5d")
    if y2 is None:
        y2 = fetch_stooq("2usy.b")
    if y2 is None:
        y2 = fetch_fred("DGS2")
    if y2 is None:
        failures.append("2Y yield")
    inverted = (y2 is not None and y10 is not None and y2 > y10)

    # ===== DXY =====
    dxy, dxy_series = fetch_value_series("DX-Y.NYB")
    dxy_change_pct = None
    if dxy_series is not None and len(dxy_series) >= 2:
        dxy_change_pct = float((dxy_series.iloc[-1] / dxy_series.iloc[-2] - 1) * 100)
    dxy_pct = percentile_1y(dxy, dxy_series)
    if dxy is None:
        failures.append("DXY")

    # ===== USD/TWD =====
    twd, _ = fetch_yf("USDTWD=X", period="5d")
    if twd is None:
        twd = fetch_stooq("usdtwd")
    if twd is None:
        failures.append("USD/TWD")

    env_score = macro_score(vix, y10_change_bps, inverted, dxy_change_pct)

    # ===== ETF（三層配置標的）=====
    etf_results = []
    for ticker, layer in ETF_LIST:
        data = analyze_ticker(ticker, layer)
        if data is None:
            failures.append(f"{ticker} price")
            etf_results.append({
                "ticker": ticker, "layer": layer, "price": None,
                "change_pct": None, "dist_high_pct": None, "rsi": None,
                "pct_1y": None, "score": 0, "note": "數據暫不可用",
            })
        else:
            etf_results.append(data)
        time.sleep(0.5)

    # ===== 個股觀察清單 =====
    watch_results = []
    for ticker, layer in WATCH_LIST:
        data = analyze_ticker(ticker, layer)
        if data is None:
            failures.append(f"{ticker} price")
            watch_results.append({
                "ticker": ticker, "layer": layer, "price": None,
                "change_pct": None, "dist_high_pct": None, "rsi": None,
                "pct_1y": None, "score": 0, "note": "數據暫不可用",
            })
        else:
            watch_results.append(data)
        time.sleep(0.5)

    # ===== 近期總經事件（官方行事曆）=====
    macro_events = load_macro_events(today, days_ahead=14)

    # ===== 本週財報 → 該股暫停加碼 =====
    earnings_map = upcoming_earnings(EARNINGS_CHECK, today)
    for r in watch_results:
        base = r["ticker"].split(".")[0]
        if base in earnings_map:
            r["note"] = (r["note"] + " " if r["note"] else "") + \
                f"⚠️ {earnings_map[base]} 財報，本週暫停加碼"

    # 排序：分數高的在前
    etf_results.sort(key=lambda r: -(r["score"] or 0))
    watch_results.sort(key=lambda r: -(r["score"] or 0))

    # ===== 決策 =====
    label, core_action, sat_action, agg_action = decide(env_score)
    layers_raw = portfolio["layers"]

    # 部位進度調整
    if days_elapsed > 0 and actual_progress > theoretical_progress * 1.0 and theoretical_progress > 0:
        progress_note = "目前超前 → 建議金額減半"
    elif days_elapsed > 0 and theoretical_progress > 0 and actual_progress < theoretical_progress * 0.5:
        progress_note = "目前落後 → 建議金額追加 20%"
    else:
        progress_note = "目前同步"

    # 衛星具體標的
    sat_pick = ""
    sat_candidates = sorted(
        [r for r in etf_results if r["layer"] == "衛星"],
        key=lambda r: -(r["score"] or 0),
    )
    if "暫停" not in sat_action and sat_candidates:
        threshold = 70 if "70" in sat_action else 60
        best = sat_candidates[0]
        if best["score"] >= threshold:
            sat_pick = f"｜建議標的：{best['ticker']}（分數 {best['score']}）"

    # 進攻層階梯（覆寫決策矩陣的建議，門檻改由 VIX / 回檔幅度決定）
    bench = analyze_ticker(AGG_BENCHMARK, "進攻基準")
    bench_dd = bench["dist_high_pct"] if bench else None
    if bench is None:
        failures.append(f"{AGG_BENCHMARK} price")
    agg = aggressive_ladder(layers_raw["aggressive"]["deployed"], vix, bench_dd)
    if agg["done"]:
        agg_action = "三階已全部開完"
    elif agg["triggered"]:
        agg_action = f"🟢 第 {agg['level']} 階觸發（{agg['reason']}），可投入 ${agg['amount']:,.0f}"
    else:
        agg_action = f"暫不動（等第 {agg['level']} 階：{agg['reason']}）"

    # ===== 持倉損益 =====
    price_lookup = {r["ticker"]: r["price"]
                    for r in (etf_results + watch_results) if r.get("price")}
    ccy_lookup = {r["ticker"]: r.get("currency", "USD")
                  for r in (etf_results + watch_results)}
    pnl = build_pnl(portfolio, price_lookup, ccy_lookup, twd)

    # ===== 今日行動：核心 DCA 時機 + 換算股數 =====
    last_core = last_trade_date(portfolio, "core")
    days_since_core = (
        (today - datetime.strptime(last_core, "%Y-%m-%d").date()).days
        if last_core else None)
    dca_amount = parse_amount(core_action) or 2300.0
    if "追加" in progress_note:
        dca_amount *= 1.2
    elif "減半" in progress_note:
        dca_amount *= 0.5
    core_remaining = layers_raw["core"].get("remaining", 0)
    core_done = core_remaining <= 200
    if core_done:
        core_action = "已買滿，不動 $0"; dca_amount = 0.0
    core_due = (not core_done) and ((days_since_core is None) or (days_since_core >= DCA_CYCLE_DAYS))
    core_plan = []
    for tk, w in CORE_SPLIT:
        p = price_lookup.get(tk)
        amt = dca_amount * w
        core_plan.append({"ticker": tk, "amount": amt,
                          "shares": (amt / p if p else None), "price": p})
    sat_etfs = sorted([r for r in etf_results if r["layer"] == "衛星"],
                      key=lambda r: -(r["score"] or 0))
    sat_best = sat_etfs[0] if sat_etfs else None

    # ===== 比對昨日 =====
    yest_files = sorted(HISTORY_DIR.glob("*.json"), reverse=True)
    prev_data = None
    for f in yest_files:
        if today_str in f.name:
            continue
        try:
            prev_data = json.loads(f.read_text())
            break
        except Exception:
            continue
    signal_change = ""
    if prev_data and prev_data.get("total_score") is not None:
        prev_score = prev_data["total_score"]
        diff = env_score - prev_score
        if abs(diff) >= 5:
            signal_change = f"📌 環境分數：{prev_score} → {env_score}（{'+' if diff>0 else ''}{diff}），訊號變化"
        else:
            signal_change = f"環境分數：{prev_score} → {env_score}（{'+' if diff>=0 else ''}{diff}），與昨日類似"

    # ===== HTML =====
    layers = layers_raw
    ctx = {
        "today": today_str,
        "deployed": portfolio["deployed"],
        "total_capital": portfolio["total_capital"],
        "remaining": portfolio["remaining"],
        "core_deployed": layers["core"]["deployed"], "core_target": layers["core"]["target"],
        "sat_deployed": layers["satellite"]["deployed"], "sat_target": layers["satellite"]["target"],
        "agg_deployed": layers["aggressive"]["deployed"], "agg_target": layers["aggressive"]["target"],
        "days_elapsed": days_elapsed,
        "theoretical_progress": theoretical_progress,
        "actual_progress": actual_progress,
        "progress_note": progress_note,
        "env_score": env_score, "label": label,
        "core_action": core_action, "sat_action": sat_action,
        "sat_pick": sat_pick, "agg_action": agg_action,
        "agg": agg, "bench_dd": bench_dd,
        "vix": vix, "vix_pct": vix_pct, "vix_note": vix_note,
        "y10": y10, "y10_pct": y10_pct, "y10_change_bps": y10_change_bps,
        "y2": y2, "inverted": inverted,
        "dxy": dxy, "dxy_pct": dxy_pct, "dxy_change_pct": dxy_change_pct,
        "twd": twd,
        "etf_results": etf_results,
        "watch_results": watch_results,
        "earnings_map": earnings_map,
        "macro_events": macro_events,
        "signal_change": signal_change,
        "failures": failures,
        # 持倉損益 + 今日行動
        "pnl": pnl,
        "core_due": core_due, "core_done": core_done, "days_since_core": days_since_core,
        "last_core": last_core, "dca_amount": dca_amount, "core_plan": core_plan,
        "sat_best": sat_best,
    }
    html = build_html(ctx)

    # ===== 寫檔 =====
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    history = {
        "date": today_str,
        "total_score": env_score,
        "vix": vix, "yield_10y": y10, "yield_2y": y2,
        "dxy": dxy, "usd_twd": twd,
        "etf_scores": {r["ticker"]: r["score"] for r in etf_results},
        "stock_scores": {r["ticker"]: r["score"] for r in watch_results},
        "upcoming_earnings": {t: str(d) for t, d in earnings_map.items()},
        "recommendation": f"{label}｜核心：{core_action}｜衛星：{sat_action}{sat_pick}｜進攻：{agg_action}",
        "portfolio_progress": actual_progress,
        "deployed_usd": portfolio["deployed"],
        "market_value_usd": pnl["total_mv"],
        "unrealized_pnl_usd": pnl["total_pnl"],
        "unrealized_return": pnl["total_ret"],
        "cost_usd": pnl["total_cost"],
        "fee_usd": pnl["total_fee"],
        "cost_twd": pnl["twd_view"]["cost"] if pnl["twd_view"] else None,
        "unrealized_pnl_twd": pnl["twd_view"]["pnl"] if pnl["twd_view"] else None,
        "unrealized_return_twd": pnl["twd_view"]["ret"] if pnl["twd_view"] else None,
        "avg_fx_cost": pnl["twd_view"]["avg_fx"] if pnl["twd_view"] else None,
        "progress_note": progress_note,
        "agg_ladder": agg,
        "agg_benchmark_drawdown": bench_dd,
        "signal_change": signal_change,
        "data_fetch_failures": failures,
    }
    (HISTORY_DIR / f"{today_str}.json").write_text(
        json.dumps(history, ensure_ascii=False, indent=2)
    )
    (HISTORY_DIR / f"{today_str}-report.html").write_text(html)
    (HISTORY_DIR / "lastrun.txt").write_text(
        f"{today_str} 執行完成，環境分數={env_score}/100，進度={actual_progress*100:.1f}%，失敗={len(failures)}\n"
    )

    # ===== 寄信 =====
    # 寄信失敗會讓整個 job 回非 0（GitHub 變紅燈並寄失敗通知到收件匣），
    # 避免再像以前一樣「明明沒寄出卻顯示成功」把問題遮住。
    # 注意：資料抓取失敗（yfinance 限流）屬正常，不會讓 job 失敗。
    email_failed = False
    if pnl["twd_view"]:
        pnl_tag = (f"｜損益 台幣 {pnl['twd_view']['ret']*100:+.1f}%"
                   f"／美元 {pnl['total_ret']*100:+.1f}%")
    elif pnl["total_ret"] is not None:
        pnl_tag = f"｜損益 {pnl['total_ret']*100:+.1f}%"
    else:
        pnl_tag = ""
    subject = (f"📊 {today_str} 投資決策日報 — 環境分數 {env_score}/100｜{label}"
               f"｜進度 {actual_progress*100:.1f}%{pnl_tag}")
    if all(k in os.environ for k in ("GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN")):
        try:
            sys.path.insert(0, str(Path(__file__).parent))
            from gmail_helper import send_message
            msg_id = send_message(
                to=os.environ.get("REPORT_RECIPIENT", "d8a2v8i1d4@gmail.com"),
                subject=subject,
                html_body=html,
            )
            print(f"[gmail] sent id={msg_id}")
        except Exception as e:
            print(f"[gmail fail] {e}", file=sys.stderr)
            traceback.print_exc()
            failures.append(f"Gmail 寄信失敗：{e}")
            email_failed = True
    else:
        print("[gmail] 未設定 GMAIL_* 環境變數，跳過寄信")

    print(f"[done] env_score={env_score}, etf_count={len(etf_results)}, failures={len(failures)}")
    for f in failures:
        print(f"  - {f}", file=sys.stderr)

    if email_failed:
        print("[fatal] 報告已產生但寄信失敗，job 以非 0 結束以觸發告警。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
