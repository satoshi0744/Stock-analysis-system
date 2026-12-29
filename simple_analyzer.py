"""
シンプル王道チャート4サイン（200日線・GC/DC・ダブルトップ・ダブルボトム）＋企業ニュース解説モジュール。

設計方針:
- 複雑な多段テクニカル条件（ADX・EMA20・上ヒゲ率・押し目幅・複雑R/Rランキング等）を排し、
  誰が見ても直感的に納得できる「王道4サイン」のみをクリーンに判定する:
    1. 200日移動平均線の上下（長期大局）
    2. ゴールデンクロス／デッドクロス（中期25×75日・長期50×200日）
    3. ダブルトップ（天井警戒）
    4. ダブルボトム（底打ち確認）
- 対象: physical_ai_watchlist.json（フィジカルAI 6社）および watchlist.json（マイ監視 9社）。
- ローカルCSV（標準ライブラリ）と price_store（オンライン差分更新）の双方に対応し、
  未来リーク防止・東証休場日ゴースト行除外を徹底する。
"""
import csv
import json
import math
import os
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


def _call_gemini(prompt, api_key, timeout=25):
    try:
        from ai_analyzer import call_gemini_api
        return call_gemini_api(prompt, api_key, timeout=timeout)
    except Exception as e:
        return None, None, str(e)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PRICES_DIR = os.path.join(BASE_DIR, "data", "prices")
DEFAULT_WATCHLIST_PATH = os.path.join(BASE_DIR, "watchlist.json")
DEFAULT_PHYSICAL_AI_PATH = os.path.join(BASE_DIR, "physical_ai_watchlist.json")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def load_watch_config(path=DEFAULT_WATCHLIST_PATH):
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {}


def load_physical_ai_config(path=DEFAULT_PHYSICAL_AI_PATH):
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {}


def _load_rows_from_csv(code, prices_dir=DEFAULT_PRICES_DIR, target_date=None, trading_dates_set=None):
    clean = str(code).replace("^", "").replace(".T", "").strip()
    csv_path = os.path.join(prices_dir, f"{clean}.csv")
    if not os.path.exists(csv_path):
        return []
    rows = []
    try:
        with open(csv_path, "r", encoding="utf-8-sig") as f:
            reader = csv.reader(f)
            next(reader, None)
            for parts in reader:
                if len(parts) < 6:
                    continue
                d = parts[0][:10]
                if target_date and d > target_date:
                    continue
                try:
                    o = float(parts[1])
                    h = float(parts[2])
                    l = float(parts[3])
                    c = float(parts[4])
                    v = float(parts[5])
                except ValueError:
                    continue
                if not (
                    math.isfinite(o) and math.isfinite(h) and math.isfinite(l)
                    and math.isfinite(c) and math.isfinite(v)
                ):
                    continue
                if o <= 0 or h <= 0 or l <= 0 or c <= 0 or v < 0:
                    continue
                if (v == 0.0 and o == h == l == c) or (
                    trading_dates_set is not None and d not in trading_dates_set and v == 0.0
                ):
                    continue
                rows.append((d, o, h, l, c, v))
    except Exception:
        return []
    dedup = {r[0]: r for r in rows}
    return [dedup[k] for k in sorted(dedup.keys())]


def _fetch_rows_online(code, target_date=None, prices_dir=DEFAULT_PRICES_DIR, trading_dates_set=None):
    """オンライン実行時は price_store.get_stock_df で日次差分を更新してから行リストを返す。"""
    try:
        from price_store import get_stock_df

        df = get_stock_df(code, target_date_str=target_date)
        if df is not None and not df.empty:
            df = df.dropna(subset=["Close"])
            rows = []
            for dt_idx, row in df.iterrows():
                d = dt_idx.strftime("%Y-%m-%d")
                if target_date and d > target_date:
                    continue
                o, h, l, c, v = (
                    float(row["Open"]),
                    float(row["High"]),
                    float(row["Low"]),
                    float(row["Close"]),
                    float(row["Volume"]),
                )
                if not (
                    math.isfinite(o) and math.isfinite(h) and math.isfinite(l)
                    and math.isfinite(c) and math.isfinite(v)
                ):
                    continue
                if o <= 0 or h <= 0 or l <= 0 or c <= 0 or v < 0:
                    continue
                if (v == 0.0 and o == h == l == c) or (
                    trading_dates_set is not None and d not in trading_dates_set and v == 0.0
                ):
                    continue
                rows.append((d, o, h, l, c, v))
            if rows:
                dedup = {r[0]: r for r in rows}
                return [dedup[k] for k in sorted(dedup.keys())]
    except Exception:
        pass
    return _load_rows_from_csv(code, prices_dir=prices_dir, target_date=target_date, trading_dates_set=trading_dates_set)


def _moving_average(values, window):
    n = len(values)
    out = [None] * n
    if n < window:
        return out
    running = sum(values[:window])
    out[window - 1] = running / window
    for i in range(window, n):
        running += values[i] - values[i - window]
        out[i] = running / window
    return out


def _detect_cross(short_ma, long_ma, lookback=10):
    """直近 lookback 営業日以内のゴールデンクロス／デッドクロスと現在の並びを返す。"""
    n = len(short_ma)
    if n < 2 or short_ma[-1] is None or long_ma[-1] is None:
        return {"event": None, "days_ago": None, "trend": "不明"}

    trend = "上向き" if short_ma[-1] >= long_ma[-1] else "下向き"
    start = max(1, n - lookback)
    for idx in range(n - 1, start - 1, -1):
        s_cur, l_cur = short_ma[idx], long_ma[idx]
        s_prv, l_prv = short_ma[idx - 1], long_ma[idx - 1]
        if None in (s_cur, l_cur, s_prv, l_prv):
            continue
        if s_prv <= l_prv and s_cur > l_cur:
            return {"event": "GC", "days_ago": (n - 1) - idx, "trend": trend}
        if s_prv >= l_prv and s_cur < l_cur:
            return {"event": "DC", "days_ago": (n - 1) - idx, "trend": trend}
    return {"event": None, "days_ago": None, "trend": trend}


def _detect_double_top_bottom(highs, lows, closes, window=60, pivot_radius=3):
    """
    直近 window 営業日から王道のダブルトップ（天井警戒）／ダブルボトム（底打ち確認）を検知する。
    """
    n = len(closes)
    if n < 20:
        return {"double_top": None, "double_bottom": None}

    start = max(0, n - window)
    h_sub = highs[start:]
    l_sub = lows[start:]
    c_sub = closes[start:]
    m = len(c_sub)
    cur_c = c_sub[-1]

    # ピボット高値（左右 pivot_radius 本より高い山）を抽出
    peak_idxs = []
    for i in range(pivot_radius, m - pivot_radius):
        v = h_sub[i]
        if v >= max(h_sub[i - pivot_radius : i]) and v >= max(h_sub[i + 1 : i + pivot_radius + 1]):
            if not peak_idxs or (i - peak_idxs[-1]) >= 4:
                peak_idxs.append(i)
            elif v > h_sub[peak_idxs[-1]]:
                peak_idxs[-1] = i

    double_top = None
    if len(peak_idxs) >= 2:
        p1, p2 = peak_idxs[-2], peak_idxs[-1]
        if (p2 - p1) >= 5 and (m - 1 - p2) <= 15:
            h1, h2 = h_sub[p1], h_sub[p2]
            peak_diff_pct = abs(h1 - h2) / max(h1, h2) * 100.0
            neckline = min(l_sub[p1 : p2 + 1])
            valley_depth_pct = (max(h1, h2) - neckline) / max(h1, h2) * 100.0
            if peak_diff_pct <= 3.5 and valley_depth_pct >= 3.0 and cur_c < min(h1, h2) * 0.985:
                span_dt = min(h1, h2) - neckline
                progress_dt = ((min(h1, h2) - cur_c) / span_dt) if span_dt > 0 else 0.0
                if cur_c <= neckline:
                    double_top = {
                        "state": "確定警戒",
                        "label": f"⚠️ ダブルトップ割れ（天井警戒・ネック{int(round(neckline)):,}円割れ）",
                        "neckline": round(neckline, 1),
                        "peak": round(max(h1, h2), 1),
                    }
                elif progress_dt >= 0.70 and cur_c <= neckline * 1.02:
                    double_top = {
                        "state": "形成注意",
                        "label": f"⚠️ ダブルトップ警戒（天井圏・ネック{int(round(neckline)):,}円接近）",
                        "neckline": round(neckline, 1),
                        "peak": round(max(h1, h2), 1),
                    }

    # ピボット安値（左右 pivot_radius 本より低い谷）を抽出
    trough_idxs = []
    for i in range(pivot_radius, m - pivot_radius):
        v = l_sub[i]
        if v <= min(l_sub[i - pivot_radius : i]) and v <= min(l_sub[i + 1 : i + pivot_radius + 1]):
            if not trough_idxs or (i - trough_idxs[-1]) >= 4:
                trough_idxs.append(i)
            elif v < l_sub[trough_idxs[-1]]:
                trough_idxs[-1] = i

    double_bottom = None
    if len(trough_idxs) >= 2:
        b1, b2 = trough_idxs[-2], trough_idxs[-1]
        if (b2 - b1) >= 5 and (m - 1 - b2) <= 15:
            l1, l2 = l_sub[b1], l_sub[b2]
            bot_diff_pct = abs(l1 - l2) / min(l1, l2) * 100.0
            neckline = max(h_sub[b1 : b2 + 1])
            bounce_height_pct = (neckline - min(l1, l2)) / min(l1, l2) * 100.0
            if bot_diff_pct <= 3.5 and bounce_height_pct >= 3.0 and cur_c > max(l1, l2) * 1.015:
                span_db = neckline - max(l1, l2)
                progress_db = ((cur_c - max(l1, l2)) / span_db) if span_db > 0 else 0.0
                if cur_c >= neckline:
                    double_bottom = {
                        "state": "底打ち突破",
                        "label": f"🔄 ダブルボトム突破（底打ち確認・ネック{int(round(neckline)):,}円超え）",
                        "neckline": round(neckline, 1),
                        "bottom": round(min(l1, l2), 1),
                    }
                elif progress_db >= 0.70 and cur_c >= neckline * 0.98:
                    double_bottom = {
                        "state": "反発兆し",
                        "label": f"🔄 ダブルボトム形成中（底打ち反発・ネック{int(round(neckline)):,}円目前）",
                        "neckline": round(neckline, 1),
                        "bottom": round(min(l1, l2), 1),
                    }

    return {"double_top": double_top, "double_bottom": double_bottom}


def evaluate_classic_four_signs(rows):
    """
    日足列 (date, open, high, low, close, volume) から王道4サインとチャート用120日データを算出する。
    """
    if len(rows) < 25:
        return None
    dates = [r[0] for r in rows]
    opens = [r[1] for r in rows]
    highs = [r[2] for r in rows]
    lows = [r[3] for r in rows]
    closes = [r[4] for r in rows]
    vols = [r[5] for r in rows]

    ma25 = _moving_average(closes, 25)
    ma50 = _moving_average(closes, 50)
    ma75 = _moving_average(closes, 75)
    ma200 = _moving_average(closes, 200)

    c_now = closes[-1]
    c_prev = closes[-2]
    diff = c_now - c_prev
    diff_pct = (diff / c_prev * 100.0) if c_prev > 0 else 0.0

    # 1. 200日移動平均線
    ma200_now = ma200[-1]
    is_above_ma200 = (c_now >= ma200_now) if ma200_now is not None else None
    ma200_diff_pct = ((c_now - ma200_now) / ma200_now * 100.0) if (ma200_now and ma200_now > 0) else None
    position = "200日線上" if is_above_ma200 else ("200日線下" if is_above_ma200 is False else "算出不足")

    # 2. ゴールデンクロス / デッドクロス（中期25×75・長期50×200）
    mid_cross = _detect_cross(ma25, ma75, lookback=10)
    long_cross = _detect_cross(ma50, ma200, lookback=15)

    # 3 & 4. ダブルトップ / ダブルボトム
    patterns = _detect_double_top_bottom(highs, lows, closes, window=60, pivot_radius=3)

    # 直感的なサインバッジリスト
    simple_signals = []
    if long_cross["event"] == "GC":
        simple_signals.append(f"🌟 長期GC(50×200 / {long_cross['days_ago']}日前)")
    elif long_cross["event"] == "DC":
        simple_signals.append(f"⚠️ 長期DC(50×200 / {long_cross['days_ago']}日前)")

    if mid_cross["event"] == "GC":
        simple_signals.append(f"🌟 中期GC(25×75 / {mid_cross['days_ago']}日前)")
    elif mid_cross["event"] == "DC":
        simple_signals.append(f"⚠️ 中期DC(25×75 / {mid_cross['days_ago']}日前)")

    if patterns["double_bottom"]:
        simple_signals.append(patterns["double_bottom"]["label"])
    if patterns["double_top"]:
        simple_signals.append(patterns["double_top"]["label"])

    # 1か月(20日)騰落率
    ret_20d = ((c_now - closes[-21]) / closes[-21] * 100.0) if len(closes) >= 21 and closes[-21] > 0 else None

    # チャート用直近120日データ
    tail_start = max(0, len(rows) - 120)
    history_data = []
    for i in range(tail_start, len(rows)):
        history_data.append({
            "time": dates[i],
            "open": round(opens[i], 2),
            "high": round(highs[i], 2),
            "low": round(lows[i], 2),
            "close": round(closes[i], 2),
            "volume": round(vols[i], 1),
            "ma25": round(ma25[i], 2) if ma25[i] is not None else None,
            "ma50": round(ma50[i], 2) if ma50[i] is not None else None,
            "ma75": round(ma75[i], 2) if ma75[i] is not None else None,
            "ma200": round(ma200[i], 2) if ma200[i] is not None else None,
        })

    return {
        "data_date": dates[-1],
        "price": int(round(c_now)),
        "price_diff": int(round(diff)),
        "price_diff_pct": round(diff_pct, 2),
        "ret_20d": round(ret_20d, 2) if ret_20d is not None else None,
        "position": position,
        "is_above_ma200": is_above_ma200,
        "ma200": round(ma200_now, 1) if ma200_now is not None else None,
        "ma200_diff_pct": round(ma200_diff_pct, 2) if ma200_diff_pct is not None else None,
        "mid_cross": mid_cross,
        "long_cross": long_cross,
        "double_top": patterns["double_top"],
        "double_bottom": patterns["double_bottom"],
        "simple_signals": simple_signals,
        "signals": simple_signals,  # 既存履歴互換キー
        "history_data": history_data,
    }


def fetch_stock_news(code, name="", limit=3, timeout=8):
    """Google News RSS から企業関連ニュースを最大3件取得する（標準ライブラリ完結）。"""
    query = f"{name} {code} 株" if name else f"{code} 株"
    url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=ja&gl=JP&ceid=JP:ja"
    news = []
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            xml_bytes = resp.read()
        root = ET.fromstring(xml_bytes)
        for it in root.findall(".//item")[:limit]:
            t_el = it.find("title")
            l_el = it.find("link")
            title = (t_el.text or "").strip() if t_el is not None else ""
            link = (l_el.text or "").strip() if l_el is not None else ""
            if title:
                news.append({"title": title, "link": link})
    except Exception:
        pass
    return news


def parse_yahoo_jp_fundamentals_html(html_text):
    """
    Yahoo!ファイナンス（日本）個別銘柄ページのHTML（Next.js RSCペイロード）から
    日本基準・株式分割反映済みの基本4指標（予想PER・実績PBR・実績ROE・予想配当利回り）を抽出する。
    未定("---"等)・非数値・範囲外は安全に None を返す（Fail-Closed）。
    """
    empty = {"per": None, "pbr": None, "roe": None, "div_yield": None, "source": "Yahoo!ファイナンス(日本)"}
    if not html_text:
        return empty

    def _extract(key, lo, hi, digits):
        # Next.js RSC エスケープ形式（\"per\":{...\"value\":\"14.88\"...}）と通常JSON形式の双方に対応
        for pat in (
            rf'\\"{key}\\":\{{[^}}]*?\\"value\\":\\"([^\\"]+)\\"',
            rf'"{key}"\s*:\s*\{{[^}}]*?"value"\s*:\s*"([^"]+)"',
        ):
            m = re.search(pat, html_text)
            if m:
                raw = m.group(1).replace(",", "").strip()
                if not raw or raw in ("---", "--", "-", "N/A"):
                    return None
                try:
                    val = float(raw)
                except ValueError:
                    return None
                if math.isfinite(val) and lo < val < hi:
                    return round(val, digits)
        return None

    return {
        "per": _extract("per", 0.0, 500.0, 1),
        "pbr": _extract("pbr", 0.0, 100.0, 2),
        "roe": _extract("roe", -200.0, 200.0, 1),
        "div_yield": _extract("shareDividendYield", 0.0, 20.0, 2),
        "source": "Yahoo!ファイナンス(日本)",
    }


def fetch_basic_fundamentals(code, latest_close=None, timeout=12):
    """
    Yahoo!ファイナンス（日本）から日本株の基本4指標（予想PER・実績PBR・実績ROE・予想配当利回り）を取得する。
    株式分割ズレのある米国 yfinance へはフォールバックせず、取得不可時は安全に None を返す。
    """
    empty = {"per": None, "pbr": None, "roe": None, "div_yield": None, "source": "Yahoo!ファイナンス(日本)"}
    clean = str(code).replace("^", "").replace(".T", "").strip()
    if not clean:
        return empty

    url = f"https://finance.yahoo.co.jp/quote/{clean}.T"
    for attempt in range(2):
        try:
            time.sleep(0.4)
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                html_text = resp.read().decode("utf-8", errors="ignore")
            parsed = parse_yahoo_jp_fundamentals_html(html_text)
            if any(parsed.get(k) is not None for k in ("per", "pbr", "roe", "div_yield")):
                return parsed
        except Exception:
            if attempt == 0:
                time.sleep(1.0)
    return empty


def format_fundamentals_text(fund):
    """基本4指標辞書を1行の読みやすいテキストへ整形する（全欠損時は空文字）。"""
    if not isinstance(fund, dict):
        return ""
    parts = []
    if fund.get("per") is not None:
        parts.append(f"PER {fund['per']:.1f}倍")
    if fund.get("pbr") is not None:
        parts.append(f"PBR {fund['pbr']:.2f}倍")
    if fund.get("roe") is not None:
        parts.append(f"ROE {fund['roe']:.1f}%")
    if fund.get("div_yield") is not None:
        parts.append(f"配当 {fund['div_yield']:.2f}%")
    return " ／ ".join(parts)


def build_simple_stock_comment(item, api_key=""):
    """王道4サイン＋企業ニュース＋（フィジカルAI立ち位置）から平易な日本語解説を生成する。"""
    pos = item.get("position", "")
    ma200_d = item.get("ma200_diff_pct")
    ma_txt = f"200日線から{ma200_d:+.1f}%" if ma200_d is not None else pos
    sigs = item.get("simple_signals") or []
    sig_txt = " ／ ".join(sigs) if sigs else "大きな転換サインなし（巡航推移）"
    mid_t = (item.get("mid_cross") or {}).get("trend", "")
    long_t = (item.get("long_cross") or {}).get("trend", "")
    thesis = item.get("thesis", "")

    # 決定論的フォールバック解説
    fb = f"{pos}（{ma_txt}）。中期線は{mid_t}・長期線は{long_t}配列。"
    if sigs:
        fb += f" サイン：{sig_txt}。"
    if thesis:
        fb += f" {thesis}"
    if not api_key:
        return fb

    news_txt = "\n".join(f"・{n['title']}" for n in (item.get("news") or [])[:3]) or "・特になし"
    theme_line = f"フィジカルAI文脈: {item.get('category', '')} — {thesis}" if thesis else ""
    fund_str = format_fundamentals_text(item.get("fundamentals"))
    fund_line = f"基本4指標: {fund_str}" if fund_str else ""
    prompt = f"""
銘柄: {item['code']} {item['name']} / 現在値: {item['price']:,}円 (前日比 {item['price_diff']:+,}円 / {item['price_diff_pct']:+.2f}%)
王道チャート状況: {pos}（{ma_txt}）、中期25×75={mid_t}、長期50×200={long_t}、点灯サイン={sig_txt}
{fund_line}
{theme_line}
最新ニュース:
{news_txt}

あなたは個人投資家を支える冷静な投資参謀です。挨拶やマークダウン記法（```・**・HTMLタグ）は一切使わず、
「①いまのチャートの流れ」「②ニュース・事業面の注目点（フィジカルAI関連ならその文脈含む）」を平易な日本語2〜3文（130〜180文字）で簡潔にまとめてください。
"""
    answer, _model, _err = _call_gemini(prompt, api_key, timeout=25)
    if answer:
        return " ".join(ln.strip() for ln in answer.splitlines() if ln.strip())
    return fb


def analyze_stock_group(
    stock_map,
    target_date=None,
    prices_dir=DEFAULT_PRICES_DIR,
    fetch_online=True,
    api_key="",
    trading_dates_set=None,
):
    """
    stock_map:
      - {"7203": "トヨタ自動車", ...} または
      - {"6954": {"name": "ファナック", "category": "...", "thesis": "..."}, ...}
    を受け取り、全銘柄の王道4サイン・ニュース・解説を返す。
    """
    results = []
    for code, meta in stock_map.items():
        if isinstance(meta, dict):
            name = meta.get("name", code)
            category = meta.get("category", "")
            thesis = meta.get("thesis", "")
        else:
            name = str(meta)
            category = ""
            thesis = ""

        rows = (
            _fetch_rows_online(code, target_date=target_date, prices_dir=prices_dir, trading_dates_set=trading_dates_set)
            if fetch_online
            else _load_rows_from_csv(code, prices_dir=prices_dir, target_date=target_date, trading_dates_set=trading_dates_set)
        )
        if not rows or len(rows) < 25:
            results.append({
                "code": code,
                "name": name,
                "category": category,
                "thesis": thesis,
                "error": True,
                "error_msg": "株価データ取得待ち（初回取得またはデータ不足）",
            })
            continue

        # オンライン本番実行時は日付照合ガード（対象日未反映データを当日扱いしない）
        if fetch_online and target_date and rows[-1][0] != target_date:
            results.append({
                "code": code,
                "name": name,
                "category": category,
                "thesis": thesis,
                "error": True,
                "error_msg": f"対象日({target_date})のデータ未反映（最新: {rows[-1][0]}）",
            })
            continue

        metrics = evaluate_classic_four_signs(rows)
        if not metrics:
            results.append({
                "code": code,
                "name": name,
                "category": category,
                "thesis": thesis,
                "error": True,
                "error_msg": "指標算出不可",
            })
            continue

        news = fetch_stock_news(code, name=name, limit=3) if fetch_online else []
        fundamentals = (
            fetch_basic_fundamentals(code, latest_close=metrics.get("price"))
            if fetch_online
            else {"per": None, "pbr": None, "roe": None, "div_yield": None}
        )
        item = {
            "code": code,
            "name": name,
            "category": category,
            "thesis": thesis,
            "error": False,
            "news": news,
            "fundamentals": fundamentals,
            **metrics,
        }
        item["ai_comment"] = build_simple_stock_comment(item, api_key=api_key)
        results.append(item)
    return results
