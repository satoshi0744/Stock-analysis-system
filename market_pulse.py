"""
市場温度計・先行指標（NVDA/TSLA）・セクターローテーション4分野・情勢見通し・音声ブリーフィング原稿モジュール。

設計方針:
- 完全無料枠（CNN公開データ取得試行＋VIX/200日線乖離/モメンタムによる決定論的フォールバック）。
- セクターローテーション4分野はローカル保存済みの data/prices/*.csv から標準ライブラリ完結で算出し、
  外部通信障害の影響を受けず、未来リーク（target_date超のデータ混入）と休場日ゴースト行を排除する。
"""
import csv
import json
import math
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone


def _call_gemini(prompt, api_key, timeout=30):
    try:
        from ai_analyzer import call_gemini_api
        return call_gemini_api(prompt, api_key, timeout=timeout)
    except Exception as e:
        return None, None, str(e)

JST = timezone(timedelta(hours=9))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PRICES_DIR = os.path.join(BASE_DIR, "data", "prices")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# セクターローテーション4分野（景気循環4局面 × 日本株プライム代表銘柄）
SECTOR_BASKETS = [
    {
        "id": "hightech",
        "name": "ハイテク・半導体・AI",
        "icon": "🚀",
        "cycle_hint": "回復初期〜成長相場で先行",
        "color": "#4fc3f7",
        "codes": ["8035", "6857", "6146", "6758", "6981", "6762"],
    },
    {
        "id": "machinery",
        "name": "機械・ロボット・景気敏感",
        "icon": "⚙️",
        "cycle_hint": "景気拡大・フィジカルAI実需で上昇",
        "color": "#ffb74d",
        "codes": ["6954", "6506", "7011", "7012", "7203", "8058"],
    },
    {
        "id": "finance",
        "name": "金融・金利連動",
        "icon": "🏦",
        "cycle_hint": "景気後半・金利上昇局面に強い",
        "color": "#ba68c8",
        "codes": ["8306", "8316", "8411", "8766", "8801"],
    },
    {
        "id": "defensive",
        "name": "ディフェンシブ・内需",
        "icon": "🛡️",
        "cycle_hint": "景気減速・リスクオフ時の避難先",
        "color": "#81c784",
        "codes": ["9432", "9433", "4568", "4519", "4502", "2802", "2914"],
    },
]


def _clamp(val, lo=0.0, hi=100.0):
    return max(lo, min(hi, float(val)))


def classify_fear_greed(score):
    """0〜100のスコアから日本語ラベル・英語キー・表示色を返す。"""
    s = _clamp(score, 0.0, 100.0)
    if s < 25.0:
        return "極度の恐怖", "Extreme Fear", "#ef5350"
    if s < 45.0:
        return "恐怖（警戒寄り）", "Fear", "#ff8a65"
    if s <= 55.0:
        return "中立", "Neutral", "#ffd54f"
    if s <= 75.0:
        return "強欲（強気寄り）", "Greed", "#81c784"
    return "極度の強欲（過熱警戒）", "Extreme Greed", "#26a69a"


def _load_csv_closes(csv_path, target_date=None, trading_dates_set=None):
    """ローカルCSVから (date, open, high, low, close) を昇順で安全読み込み（ゴースト行除外）。"""
    if not os.path.exists(csv_path):
        return []
    rows = []
    try:
        with open(csv_path, "r", encoding="utf-8-sig") as f:
            reader = csv.reader(f)
            next(reader, None)
            for parts in reader:
                if len(parts) < 5:
                    continue
                d = parts[0][:10]
                if target_date and d > target_date:
                    continue
                try:
                    o = float(parts[1])
                    h = float(parts[2])
                    l = float(parts[3])
                    c = float(parts[4])
                    v = float(parts[5]) if len(parts) >= 6 and parts[5] != "" else None
                except ValueError:
                    continue
                if not (math.isfinite(o) and math.isfinite(h) and math.isfinite(l) and math.isfinite(c)):
                    continue
                if c <= 0:
                    continue
                if v is not None:
                    if (not math.isfinite(v)) or v < 0:
                        continue
                    if (v == 0.0 and o == h == l == c) or (
                        trading_dates_set is not None and d not in trading_dates_set and v == 0.0
                    ):
                        continue
                rows.append((d, o, h, l, c))
    except Exception:
        return []
    dedup = {r[0]: r for r in rows}
    return [dedup[k] for k in sorted(dedup.keys())]


def _sync_symbol_online(code, target_date=None):
    """オンライン実行時に price_store.get_stock_df で最新営業日までのCSV差分を確実更新する。"""
    try:
        from price_store import get_stock_df
        get_stock_df(code, target_date_str=target_date)
    except Exception:
        pass


def load_nikkei_summary(prices_dir=DEFAULT_PRICES_DIR, target_date=None, fetch_online=False):
    """N225.csv から日経平均の最新値・前日比・200日線・20日騰落率・営業日集合を算出する。"""
    if fetch_online:
        _sync_symbol_online("^N225", target_date=target_date)
    nk_path = os.path.join(prices_dir, "N225.csv")
    rows = _load_csv_closes(nk_path, target_date=target_date, trading_dates_set=None)
    if len(rows) < 2:
        return {
            "ok": False,
            "date": target_date or "",
            "close": 0,
            "diff": 0,
            "diff_pct": 0.0,
            "open": 0,
            "high": 0,
            "low": 0,
            "ma25": None,
            "ma200": None,
            "is_above_ma200": None,
            "ma200_diff_pct": None,
            "ret_20d": None,
            "status_text": "日経平均データ取得失敗",
            "trading_dates_set": set(),
        }

    trading_dates_set = {r[0] for r in rows}
    latest = rows[-1]
    prev = rows[-2]
    closes = [r[4] for r in rows]
    close_val = latest[4]
    prev_val = prev[4]
    diff = close_val - prev_val
    diff_pct = (diff / prev_val * 100.0) if prev_val > 0 else 0.0

    ma25 = (sum(closes[-25:]) / 25.0) if len(closes) >= 25 else None
    ma200 = (sum(closes[-200:]) / 200.0) if len(closes) >= 200 else None
    is_above_ma200 = (close_val > ma200) if ma200 else None
    ma200_diff_pct = ((close_val - ma200) / ma200 * 100.0) if (ma200 and ma200 > 0) else None
    ret_20d = ((close_val - closes[-21]) / closes[-21] * 100.0) if len(closes) >= 21 and closes[-21] > 0 else None

    if is_above_ma200 is True and ma25 is not None and close_val > ma25:
        status_text = "🟩 良好（200日線・25日線ともに上）"
    elif is_above_ma200 is True:
        status_text = "🟨 調整局面（200日線上・25日線下）"
    elif is_above_ma200 is False:
        status_text = "⚠️ 警戒（200日線割れ）"
    else:
        status_text = "判定不能"

    return {
        "ok": True,
        "date": latest[0],
        "open": int(round(latest[1])),
        "high": int(round(latest[2])),
        "low": int(round(latest[3])),
        "close": int(round(close_val)),
        "diff": int(round(diff)),
        "diff_pct": round(diff_pct, 2),
        "ma25": round(ma25, 1) if ma25 is not None else None,
        "ma200": round(ma200, 1) if ma200 is not None else None,
        "is_above_ma200": is_above_ma200,
        "ma200_diff_pct": round(ma200_diff_pct, 2) if ma200_diff_pct is not None else None,
        "ret_20d": round(ret_20d, 2) if ret_20d is not None else None,
        "status_text": status_text,
        "trading_dates_set": trading_dates_set,
    }


def _fetch_single_headline(query, timeout=8):
    """Google News RSS から関連ニュース見出しを1件だけ無料取得する。"""
    try:
        q = urllib.parse.quote(query)
        url = f"https://news.google.com/rss/search?q={q}&hl=ja&gl=JP&ceid=JP:ja"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            xml_bytes = resp.read()
        root = ET.fromstring(xml_bytes)
        item = root.find(".//item")
        if item is not None:
            title_el = item.find("title")
            if title_el is not None and title_el.text:
                return title_el.text.strip()
    except Exception:
        pass
    return ""


def fetch_macro_news_headlines(limit=5, timeout=8):
    """Yahoo!ニュース（経済）またはGoogle Newsから最新マクロ見出しを取得する。"""
    urls = [
        "https://news.yahoo.co.jp/rss/topics/business.xml",
        "https://news.google.com/rss/search?q=" + urllib.parse.quote("日経平均 OR 米国株 OR FRB OR 日銀") + "&hl=ja&gl=JP&ceid=JP:ja",
    ]
    out = []
    seen = set()
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                xml_bytes = resp.read()
            root = ET.fromstring(xml_bytes)
            for item in root.findall(".//item"):
                t_el = item.find("title")
                l_el = item.find("link")
                title = (t_el.text or "").strip() if t_el is not None else ""
                link = (l_el.text or "").strip() if l_el is not None else ""
                if title and title not in seen:
                    seen.add(title)
                    out.append({"title": title, "link": link})
                if len(out) >= limit:
                    return out
        except Exception:
            continue
    return out


def fetch_us_and_leading_indicators(fetch_online=True):
    """
    S&P500・VIX・ドル円、およびフィジカルAI先行指標（NVDA・TSLA）の数値と簡単な動きを取得する。
    """
    specs = [
        ("sp500", "^GSPC", "S&P500", "pt", False, ""),
        ("vix", "^VIX", "VIX恐怖指数", "", False, ""),
        ("usdjpy", "JPY=X", "ドル円", "円", False, ""),
        ("nvda", "NVDA", "NVIDIA", "$", True, "NVIDIA AI 半導体 株"),
        ("tsla", "TSLA", "Tesla", "$", True, "テスラ 自動運転 Optimus 株"),
    ]
    result = {}
    yf_mod = None
    if fetch_online:
        try:
            import yfinance as yf_mod  # noqa: F401
        except Exception:
            yf_mod = None

    for key, symbol, label, unit, is_leader, news_query in specs:
        entry = {
            "key": key,
            "symbol": symbol,
            "name": label,
            "unit": unit,
            "ok": False,
            "price": None,
            "diff": None,
            "diff_pct": None,
            "ma200": None,
            "is_above_ma200": None,
            "ma200_diff_pct": None,
            "ret_5d": None,
            "ret_20d": None,
            "movement_note": "データ取得待ち",
            "headline": "",
        }
        if yf_mod is not None:
            try:
                hist = yf_mod.Ticker(symbol).history(period="1y")
                if hist is not None and not hist.empty and "Close" in hist.columns:
                    closes = [float(x) for x in hist["Close"].dropna().tolist() if math.isfinite(float(x)) and float(x) > 0]
                    if len(closes) >= 2:
                        c_now = closes[-1]
                        c_prev = closes[-2]
                        diff = c_now - c_prev
                        diff_pct = (diff / c_prev * 100.0) if c_prev > 0 else 0.0
                        ma200 = (sum(closes[-200:]) / 200.0) if len(closes) >= 200 else None
                        is_above = (c_now > ma200) if ma200 else None
                        ma200_diff = ((c_now - ma200) / ma200 * 100.0) if (ma200 and ma200 > 0) else None
                        r5 = ((c_now - closes[-6]) / closes[-6] * 100.0) if len(closes) >= 6 else None
                        r20 = ((c_now - closes[-21]) / closes[-21] * 100.0) if len(closes) >= 21 else None

                        # 簡単な動きのひとこと要約
                        parts = []
                        if is_above is True:
                            parts.append("200日線上")
                        elif is_above is False:
                            parts.append("200日線下")
                        if r20 is not None:
                            if r20 >= 5.0:
                                parts.append(f"1か月堅調({r20:+.1f}%)")
                            elif r20 <= -5.0:
                                parts.append(f"1か月調整({r20:+.1f}%)")
                            else:
                                parts.append(f"1か月横ばい({r20:+.1f}%)")

                        entry.update({
                            "ok": True,
                            "price": round(c_now, 2),
                            "diff": round(diff, 2),
                            "diff_pct": round(diff_pct, 2),
                            "ma200": round(ma200, 2) if ma200 is not None else None,
                            "is_above_ma200": is_above,
                            "ma200_diff_pct": round(ma200_diff, 2) if ma200_diff is not None else None,
                            "ret_5d": round(r5, 2) if r5 is not None else None,
                            "ret_20d": round(r20, 2) if r20 is not None else None,
                            "movement_note": "・".join(parts) if parts else "推移確認中",
                        })
            except Exception:
                pass
        if fetch_online and is_leader and news_query:
            entry["headline"] = _fetch_single_headline(news_query)
        result[key] = entry
    return result


def compute_proxy_fear_and_greed(vix_val=None, ma200_diff_pct=None, ret_20d=None):
    """
    CNN公開データ取得不可時の完全無料フォールバック算出（0〜100）。
    VIX水準（50%）・主要指数の200日線乖離（30%）・20日モメンタム（20%）を加重合成する。
    """
    components = []
    if vix_val is not None and vix_val > 0:
        # VIX 12 -> 90, VIX 20 -> 50, VIX 35 -> 10
        vix_score = _clamp(50.0 + (20.0 - float(vix_val)) * 3.5, 5.0, 95.0)
        components.append((vix_score, 0.50, f"VIX {vix_val:.1f}"))
    if ma200_diff_pct is not None:
        # 200日線乖離 +10% -> 85, 0% -> 50, -10% -> 15
        ma_score = _clamp(50.0 + float(ma200_diff_pct) * 3.5, 5.0, 95.0)
        components.append((ma_score, 0.30, f"200日線比 {ma200_diff_pct:+.1f}%"))
    if ret_20d is not None:
        # 20日騰落 +6% -> 80, 0% -> 50, -6% -> 20
        mom_score = _clamp(50.0 + float(ret_20d) * 5.0, 5.0, 95.0)
        components.append((mom_score, 0.20, f"20日騰落 {ret_20d:+.1f}%"))

    if not components:
        score = 50.0
        basis = "データ不足のため中立表示"
    else:
        total_w = sum(w for _, w, _ in components)
        score = round(sum(s * w for s, w, _ in components) / total_w, 1)
        basis = " / ".join(txt for _, _, txt in components)

    label_ja, label_en, color = classify_fear_greed(score)
    return {
        "score": score,
        "label_ja": label_ja,
        "label_en": label_en,
        "color": color,
        "source": "独自市場温度計（VIX・200日線乖離・モメンタム合成）",
        "basis": basis,
        "prev_close": None,
    }


def fetch_fear_and_greed(global_ind=None, nikkei_summary=None, fetch_online=True, timeout=8):
    """
    CNN Fear & Greed Index の無料公開エンドポイントを取得試行し、
    制限・通信エラー時は VIX・200日線乖離・20日騰落からの独自合成へ安全フォールバックする。
    """
    if fetch_online:
        url = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json",
                    "Referer": "https://edition.cnn.com/markets/fear-and-greed",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            fg = payload.get("fear_and_greed") or {}
            raw_score = fg.get("score")
            if raw_score is not None:
                score = round(_clamp(float(raw_score), 0.0, 100.0), 1)
                prev_c = fg.get("previous_close")
                label_ja, label_en, color = classify_fear_greed(score)
                return {
                    "score": score,
                    "label_ja": label_ja,
                    "label_en": label_en,
                    "color": color,
                    "source": "CNN Fear & Greed Index",
                    "basis": f"米国市場心理指数（前日: {round(float(prev_c), 1)}）" if prev_c is not None else "米国市場心理指数",
                    "prev_close": round(float(prev_c), 1) if prev_c is not None else None,
                }
        except Exception:
            pass

    g = global_ind or {}
    nk = nikkei_summary or {}
    vix_val = (g.get("vix") or {}).get("price")
    sp = g.get("sp500") or {}
    ma200_diff = sp.get("ma200_diff_pct") if sp.get("ma200_diff_pct") is not None else nk.get("ma200_diff_pct")
    ret_20d = sp.get("ret_20d") if sp.get("ret_20d") is not None else nk.get("ret_20d")
    return compute_proxy_fear_and_greed(vix_val=vix_val, ma200_diff_pct=ma200_diff, ret_20d=ret_20d)


def compute_sector_rotation(
    prices_dir=DEFAULT_PRICES_DIR,
    target_date=None,
    trading_dates_set=None,
    fetch_online=False,
):
    """
    日本株4分野（ハイテク/AI・機械/ロボット・金融・ディフェンシブ）の
    1週(5日)・1か月(20日)・3か月(60日)平均騰落率および200日線上比率を算出する。
    fetch_online=True 時は全構成銘柄のCSVを最新差分更新し、対象日未反映銘柄の混在集計を防ぐ。
    """
    if trading_dates_set is None:
        if fetch_online:
            _sync_symbol_online("^N225", target_date=target_date)
        nk_rows = _load_csv_closes(os.path.join(prices_dir, "N225.csv"), target_date=target_date)
        trading_dates_set = {r[0] for r in nk_rows} if nk_rows else None

    sectors = []
    for spec in SECTOR_BASKETS:
        r5_list, r20_list, r60_list = [], [], []
        above_200_cnt, total_200_cnt = 0, 0
        loaded_codes = []

        for code in spec["codes"]:
            if fetch_online:
                _sync_symbol_online(code, target_date=target_date)
            rows = _load_csv_closes(
                os.path.join(prices_dir, f"{code}.csv"),
                target_date=target_date,
                trading_dates_set=trading_dates_set,
            )
            if len(rows) < 6:
                continue
            # オンライン本番時は対象日未反映の古いCSV銘柄を最新日銘柄と混在集計しない
            if fetch_online and target_date and rows[-1][0] != target_date:
                continue
            loaded_codes.append(code)
            closes = [r[4] for r in rows]
            c_now = closes[-1]
            if len(closes) >= 6 and closes[-6] > 0:
                r5_list.append((c_now - closes[-6]) / closes[-6] * 100.0)
            if len(closes) >= 21 and closes[-21] > 0:
                r20_list.append((c_now - closes[-21]) / closes[-21] * 100.0)
            if len(closes) >= 61 and closes[-61] > 0:
                r60_list.append((c_now - closes[-61]) / closes[-61] * 100.0)
            if len(closes) >= 200:
                ma200 = sum(closes[-200:]) / 200.0
                total_200_cnt += 1
                if c_now > ma200:
                    above_200_cnt += 1

        avg_5d = round(sum(r5_list) / len(r5_list), 2) if r5_list else 0.0
        avg_20d = round(sum(r20_list) / len(r20_list), 2) if r20_list else 0.0
        avg_60d = round(sum(r60_list) / len(r60_list), 2) if r60_list else 0.0
        above_pct = round(above_200_cnt / total_200_cnt * 100.0, 0) if total_200_cnt > 0 else 0.0

        sectors.append({
            "id": spec["id"],
            "name": spec["name"],
            "icon": spec["icon"],
            "cycle_hint": spec["cycle_hint"],
            "color": spec["color"],
            "sample_count": len(loaded_codes),
            "ret_5d": avg_5d,
            "ret_20d": avg_20d,
            "ret_60d": avg_60d,
            "above_ma200_pct": int(above_pct),
            "above_ma200_ratio_text": f"{above_200_cnt}/{total_200_cnt}",
        })

    ranked = sorted(sectors, key=lambda x: x["ret_20d"], reverse=True)
    if len(ranked) >= 2:
        top_s = ranked[0]
        bot_s = ranked[-1]
        flow_summary = (
            f"直近1か月は {top_s['icon']}{top_s['name']}({top_s['ret_20d']:+.1f}%) が資金流入トップ、"
            f"{bot_s['icon']}{bot_s['name']}({bot_s['ret_20d']:+.1f}%) が相対的に一服傾向。"
        )
    else:
        flow_summary = "セクター集計データ不足"

    return {
        "sectors": sectors,
        "ranked_ids_20d": [s["id"] for s in ranked],
        "leader": ranked[0] if ranked else None,
        "laggard": ranked[-1] if ranked else None,
        "flow_summary": flow_summary,
    }


def compute_japan_fear_and_greed(
    nikkei_summary,
    sector_rot,
    prices_dir=DEFAULT_PRICES_DIR,
    target_date=None,
    trading_dates_set=None,
    fetch_online=False,
):
    """
    日本株の市場心理温度計（日本版 Fear & Greed：0〜100）を完全無料で算出する。
    構成要素（CNN Fear & Greed と同じ4本柱）:
      1. 日経200日線モメンタム (30%)
      2. 日本株の過熱・市場の幅（25日騰落レシオ相当＋200日線上比率） (30%)
      3. 日本株の恐怖度（日経VI取得試行、不可時は日経20日実現ボラ年率%） (25%)
      4. 攻め vs 守り（ハイテク＆機械 vs ディフェンシブの20日リターン差） (15%)
    """
    nk = nikkei_summary or {}
    components = []
    basis_parts = []

    # 1. 日経200日線乖離（+10% -> 85, 0% -> 50, -10% -> 15）
    ma200_diff = nk.get("ma200_diff_pct")
    if ma200_diff is not None and math.isfinite(float(ma200_diff)):
        s_mom = _clamp(50.0 + float(ma200_diff) * 3.5, 5.0, 95.0)
        components.append((s_mom, 0.30))
        basis_parts.append(f"日経200日線比 {ma200_diff:+.1f}%")

    # 2. 日本株の市場の幅（代表24社の25日騰落レシオ相当 ＋ 200日線上比率）
    all_codes = []
    for b in SECTOR_BASKETS:
        all_codes.extend(b["codes"])
    adv_total, dec_total = 0, 0
    for code in all_codes:
        rows = _load_csv_closes(
            os.path.join(prices_dir, f"{code}.csv"),
            target_date=target_date,
            trading_dates_set=trading_dates_set,
        )
        if len(rows) < 26:
            continue
        if fetch_online and target_date and rows[-1][0] != target_date:
            continue
        closes = [r[4] for r in rows[-26:]]
        for idx in range(1, len(closes)):
            if closes[idx] > closes[idx - 1]:
                adv_total += 1
            elif closes[idx] < closes[idx - 1]:
                dec_total += 1

    sectors = (sector_rot or {}).get("sectors") or []
    above_vals = [float(s["above_ma200_pct"]) for s in sectors if s.get("sample_count", 0) > 0]
    breadth_sub = []
    toraku_ratio = None
    if dec_total > 0 and (adv_total + dec_total) >= 50:
        toraku_ratio = (adv_total / dec_total) * 100.0
        # 騰落レシオ 70% -> 15, 100% -> 50, 130% -> 85
        s_toraku = _clamp(50.0 + (toraku_ratio - 100.0) * (35.0 / 30.0), 5.0, 95.0)
        breadth_sub.append(s_toraku)
        basis_parts.append(f"25日騰落比 {toraku_ratio:.0f}%")
    if above_vals:
        avg_above = sum(above_vals) / len(above_vals)
        breadth_sub.append(_clamp(avg_above, 5.0, 95.0))
        basis_parts.append(f"200日線上 {avg_above:.0f}%")
    if breadth_sub:
        components.append((sum(breadth_sub) / len(breadth_sub), 0.30))

    # 3. 日本株ボラティリティ恐怖度（日経VI試行 -> 日経20日実現ボラ年率%フォールバック）
    jp_vol_val = None
    jp_vol_label = ""
    if fetch_online:
        try:
            import yfinance as yf_mod
            hist = yf_mod.Ticker("^JNIV").history(period="1mo")
            if hist is not None and not hist.empty and "Close" in hist.columns:
                vals = [float(x) for x in hist["Close"].dropna().tolist() if math.isfinite(float(x)) and float(x) > 0]
                if vals:
                    jp_vol_val = vals[-1]
                    jp_vol_label = f"日経VI {jp_vol_val:.1f}"
        except Exception:
            pass
    if jp_vol_val is None:
        nk_rows = _load_csv_closes(os.path.join(prices_dir, "N225.csv"), target_date=target_date)
        if len(nk_rows) >= 21:
            cs = [r[4] for r in nk_rows[-21:]]
            rets = [math.log(cs[i] / cs[i - 1]) for i in range(1, len(cs)) if cs[i] > 0 and cs[i - 1] > 0]
            if len(rets) >= 10:
                mean_r = sum(rets) / len(rets)
                var_r = sum((r - mean_r) ** 2 for r in rets) / (len(rets) - 1)
                jp_vol_val = math.sqrt(var_r) * math.sqrt(252.0) * 100.0
                jp_vol_label = f"日経20日変動率 {jp_vol_val:.1f}%"
    if jp_vol_val is not None and math.isfinite(jp_vol_val):
        # 年率ボラ/日経VI: 12% -> 85, 20% -> 50, 35% -> 10
        s_vol = _clamp(50.0 + (20.0 - jp_vol_val) * 3.0, 5.0, 95.0)
        components.append((s_vol, 0.25))
        basis_parts.append(jp_vol_label)

    # 4. 攻め vs 守り（リスク選好度：ハイテク＆機械の平均20日騰落 - ディフェンシブ20日騰落）
    sec_map = {s["id"]: s for s in sectors if s.get("sample_count", 0) > 0}
    if "hightech" in sec_map and "machinery" in sec_map and "defensive" in sec_map:
        offense = (float(sec_map["hightech"]["ret_20d"]) + float(sec_map["machinery"]["ret_20d"])) / 2.0
        defense = float(sec_map["defensive"]["ret_20d"])
        spread = offense - defense
        # +8% -> 80, 0% -> 50, -8% -> 20
        s_pref = _clamp(50.0 + spread * 3.75, 5.0, 95.0)
        components.append((s_pref, 0.15))
        basis_parts.append(f"攻めvs守り {spread:+.1f}%")

    if not components:
        score = 50.0
        basis = "データ不足のため中立表示"
    else:
        tw = sum(w for _, w in components)
        score = round(sum(s * w for s, w in components) / tw, 1)
        basis = " / ".join(basis_parts)

    label_ja, label_en, color = classify_fear_greed(score)
    return {
        "score": score,
        "label_ja": label_ja,
        "label_en": label_en,
        "color": color,
        "source": "🇯🇵 日本株 市場温度計（日経200日線・騰落比・変動率・攻めvs守り合成）",
        "basis": basis,
        "toraku_ratio": round(toraku_ratio, 1) if toraku_ratio is not None else None,
        "jp_volatility": round(jp_vol_val, 1) if jp_vol_val is not None else None,
    }


def generate_market_outlook(market_pulse, trusted_feed=None, api_key=""):
    """市場温度計（日米）・セクター4分野・先行指標・信頼発信者トピックから情勢見通し（4行）を生成する。"""
    jp_fg = market_pulse.get("japan_fear_greed") or {}
    us_fg = market_pulse.get("fear_greed") or {}
    nk = market_pulse.get("nikkei") or {}
    gl = market_pulse.get("global") or {}
    sr = market_pulse.get("sector_rotation") or {}
    m_news = market_pulse.get("macro_news") or []

    nvda = gl.get("nvda") or {}
    tsla = gl.get("tsla") or {}
    nk_close = nk.get("close") or 0
    nk_diff = nk.get("diff") or 0
    nk_diff_pct = nk.get("diff_pct") or 0.0

    # APIなし・途中切れ時の決定論的フォールバック（必ず4行完結）
    fallback_lines = [
        f"・【いまの相場温度】日本株温度計は{jp_fg.get('score', 50):.0f}/100（{jp_fg.get('label_ja', '中立')}）、米国CNNは{us_fg.get('score', 50):.0f}/100（{us_fg.get('label_ja', '中立')}）。日経平均は{nk_close:,}円（前日比{nk_diff:+,}円／{nk.get('status_text', '')}）です。",
        f"・【資金の流れ】{sr.get('flow_summary', 'セクター動向を確認中')}",
    ]
    if nvda.get("ok") or tsla.get("ok"):
        p_txt = []
        if nvda.get("ok"):
            p_txt.append(f"NVIDIA {nvda['price']:,}ドル({nvda['diff_pct']:+.1f}%・{nvda['movement_note']})")
        if tsla.get("ok"):
            p_txt.append(f"Tesla {tsla['price']:,}ドル({tsla['diff_pct']:+.1f}%・{tsla['movement_note']})")
        fallback_lines.append(f"・【フィジカルAI潮流】米国先行指標は{' ／ '.join(p_txt)}。")
    else:
        fallback_lines.append("・【フィジカルAI潮流】ロボット・精密部品を中心に中長期の実需と個別ニュースを継続確認します。")
    fallback_lines.append("・【今後の見通し・構え方】日米の温度差と200日線の大局を踏まえ、無理な飛び乗りを避けて押し目や底打ち確認（ダブルボトム等）を重視してください。")
    fallback_text = "\n".join(fallback_lines)

    if not api_key:
        return fallback_text

    sector_txt = "\n".join(
        f"  - {s['name']}: 1週{s['ret_5d']:+.1f}% / 1か月{s['ret_20d']:+.1f}% / 3か月{s['ret_60d']:+.1f}% (200日線上 {s['above_ma200_ratio_text']})"
        for s in (sr.get("sectors") or [])
    )
    news_txt = "\n".join(f"  - {n['title']}" for n in m_news[:5]) or "  - 特になし"
    curator_items = []
    for c in ((trusted_feed or {}).get("curators") or []):
        for it in (c.get("items") or [])[:2]:
            curator_items.append(f"  - [{c['name']}] {it['title']}")
    curator_txt = "\n".join(curator_items[:5]) or "  - 取得なし"

    prompt = f"""
あなたは忙しい管理職の個人投資家を支える冷静で誠実な投資参謀です。挨拶不要。
以下の一次データをもとに、「最近の相場情勢と今後の見通し」を専門用語をかみ砕いた平易な日本語で、必ず以下の4項目すべてを最後まで書き切ってください（合計260〜360文字程度）。
※マークダウン記法（```や**等）は使わず、行頭「・」のプレーンテキスト4行のみで出力すること。煽り表現は禁止。

【一次データ】
・日本株温度計: {jp_fg.get('score')}/100 ({jp_fg.get('label_ja')}) [{jp_fg.get('basis')}]
・米国CNN Fear & Greed: {us_fg.get('score')}/100 ({us_fg.get('label_ja')})
・日経平均: {nk_close:,}円 (前日比 {nk_diff:+,}円 / {nk_diff_pct:+.2f}% / {nk.get('status_text', '')})
・S&P500: {(gl.get('sp500') or {}).get('price')} ({(gl.get('sp500') or {}).get('diff_pct')}%) / VIX: {(gl.get('vix') or {}).get('price')} / ドル円: {(gl.get('usdjpy') or {}).get('price')}円
・フィジカルAI先行指標: NVIDIA={nvda.get('price')}$({nvda.get('diff_pct')}% / {nvda.get('movement_note')}), Tesla={tsla.get('price')}$({tsla.get('diff_pct')}% / {tsla.get('movement_note')})
・日本株セクターローテーション4分野:
{sector_txt}
・最新マクロニュース:
{news_txt}
・信頼発信者・フィジカルAI最新トピック:
{curator_txt}

【出力項目（必ず4行すべて完結させること）】
・【いまの相場温度】日米の温度差と日経200日線から見た現在地
・【資金の流れ】4分野セクターローテーションから読み取れる資金シフト
・【フィジカルAI潮流】NVDA/TSLAや最新発信から見える追い風・注意点
・【今後の見通し・構え方】今後1〜4週間で意識すべきポイント（無理な買い控え含む）
"""
    answer, _model, _err = _call_gemini(prompt, api_key, timeout=30)
    if answer:
        cleaned = [ln.strip() for ln in answer.splitlines() if ln.strip()]
        joined = "\n".join(cleaned[:6])
        # 途中切れ・極端な短文ガード（3行未満 or 120文字未満 or 末尾が句点等で閉じていない場合は安全フォールバック）
        ends_cleanly = joined.endswith(("。", "）", ")", "！", "!"))
        if len(cleaned) >= 3 and len(joined) >= 120 and ends_cleanly:
            return joined
        print(f"⚠️ [market_pulse] AI情勢見通しが不完全（{len(cleaned)}行/{len(joined)}字）のためフォールバック採用")
    return fallback_text


def _fmt_date_ja(date_str):
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", str(date_str or ""))
    if m:
        return f"{int(m.group(1))}年{int(m.group(2))}月{int(m.group(3))}日"
    return str(date_str or "本日")


def _fmt_pct_ja(val):
    if val is None or not math.isfinite(float(val)):
        return "横ばい"
    v = float(val)
    if v > 0:
        return f"プラス{abs(v):.1f}パーセント"
    if v < 0:
        return f"マイナス{abs(v):.1f}パーセント"
    return "プラスマイナスゼロパーセント"


def _clean_for_speech(text):
    """音声読み上げ用に絵文字・記号・英略語を自然な日本語へ整形する。"""
    s = str(text or "")
    s = re.sub(r"(\d+(?:\.\d+)?)\s*/\s*100", r"100点満点中\1点", s)
    replacements = [
        ("長期GC", "長期ゴールデンクロス"),
        ("中期GC", "中期ゴールデンクロス"),
        ("長期DC", "長期デッドクロス"),
        ("中期DC", "中期デッドクロス"),
        ("GC", "ゴールデンクロス"),
        ("DC", "デッドクロス"),
        ("NVDA", "エヌビディア"),
        ("TSLA", "テスラ"),
        ("NVIDIA", "エヌビディア"),
        ("Tesla", "テスラ"),
        ("Fear & Greed", "フィアーアンドグリード"),
        ("HD", "ホールディングス"),
        ("&", "アンド"),
        ("＆", "アンド"),
        ("【", ""),
        ("】", "。"),
        ("：", "、"),
        (":", "、"),
        ("／", "、"),
        ("・", ""),
        ("×", "と"),
        ("｜", "、"),
    ]
    for old, new in replacements:
        s = s.replace(old, new)
    # 社名末尾の単独「G」（ソニーG、ソフトバンクG等）を読みやすく変換
    s = re.sub(r"(?<=[\u3040-\u30FF\u4E00-\u9FFF])G(?=$|[\s、。])", "グループ", s)
    # 括弧内の日付・数値記号や絵文字・記号類を除去
    s = re.sub(r"\([^)]*\)", "", s)
    s = re.sub(r"（[^）]*）", "", s)
    s = re.sub(r"[^\u3000-\u303F\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF0-9A-Za-z。、,.%％\sー]", "", s)
    s = s.replace("%", "パーセント").replace("％", "パーセント")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def build_voice_briefing_script(
    market_pulse,
    trusted_feed=None,
    physical_ai_items=None,
    watch_items=None,
    classic_signals=None,
):
    """
    ダッシュボードのブラウザ音声読み上げ（Web Speech API）向けの自然な日本語台本を生成する。
    絵文字・記号・英略語を排し、耳で聞いて30〜60秒で流れが掴める語り口にする。
    """
    nk = market_pulse.get("nikkei") or {}
    jp_fg = market_pulse.get("japan_fear_greed") or {}
    us_fg = market_pulse.get("fear_greed") or {}
    gl = market_pulse.get("global") or {}
    sr = market_pulse.get("sector_rotation") or {}

    date_ja = _fmt_date_ja(nk.get("date") or datetime.now(JST).strftime("%Y-%m-%d"))
    parts = [f"{date_ja}時点のマーケットブリーフィングをお伝えします。"]

    if nk.get("ok"):
        d_val = nk.get("diff") or 0
        d_sign = "プラス" if d_val > 0 else ("マイナス" if d_val < 0 else "変わらず")
        above = nk.get("is_above_ma200")
        if above is True:
            ma_pos = "200日移動平均線の上で長期上昇帯にあります"
        elif above is False:
            ma_pos = "200日移動平均線の下で警戒局面にあります"
        else:
            ma_pos = "200日移動平均線との位置関係は集計中です"
        parts.append(
            f"日経平均株価は{nk.get('close', 0):,}円、前日比{d_sign}{abs(d_val):,}円。現在は{ma_pos}。"
        )

    if jp_fg:
        parts.append(
            f"日本株の市場温度計は100点満点中{jp_fg.get('score', 50):.0f}点、判定は{_clean_for_speech(jp_fg.get('label_ja', '中立'))}。"
            f"米国フィアーアンドグリード指数は{us_fg.get('score', 50):.0f}点、{_clean_for_speech(us_fg.get('label_ja', '中立'))}です。"
        )
    else:
        parts.append(
            f"市場の心理温度計、フィアーアンドグリード指数は100点満点中{us_fg.get('score', 50):.0f}点、判定は{_clean_for_speech(us_fg.get('label_ja', '中立'))}です。"
        )

    leader = sr.get("leader")
    laggard = sr.get("laggard")
    if leader and laggard:
        parts.append(
            f"セクターローテーション4分野では、直近1か月で{leader['name']}が{_fmt_pct_ja(leader['ret_20d'])}と最も強く、"
            f"一方{laggard['name']}は{_fmt_pct_ja(laggard['ret_20d'])}と一服しています。"
        )

    nvda = gl.get("nvda") or {}
    tsla = gl.get("tsla") or {}
    us_parts = []
    if nvda.get("ok"):
        us_parts.append(f"エヌビディアが前日比{_fmt_pct_ja(nvda.get('diff_pct'))}")
    if tsla.get("ok"):
        us_parts.append(f"テスラが前日比{_fmt_pct_ja(tsla.get('diff_pct'))}")
    if us_parts:
        parts.append("米国フィジカルAI先行指標は、" + "、".join(us_parts) + "でした。")

    # 王道4サイン点灯銘柄のハイライト（絵文字・略語を完全クリーン化）
    highlighted = []
    for grp_items in (physical_ai_items or [], watch_items or []):
        for it in grp_items:
            if it.get("error"):
                continue
            sigs = it.get("simple_signals") or []
            notable = [s for s in sigs if any(k in s for k in ("GC", "DC", "ダブルボトム", "ダブルトップ"))]
            if notable:
                highlighted.append(f"{it['name']}に{_clean_for_speech(notable[0])}")
    if highlighted:
        parts.append("監視銘柄の注目サインとして、" + "、".join(highlighted[:4]) + "が点灯しています。")
    else:
        parts.append("監視銘柄に大きな転換サインの同時点灯はなく、落ち着いた推移です。")

    # 東証プライム100銘柄の当日初達成サイン（0〜数社）
    cs = classic_signals if isinstance(classic_signals, dict) else None
    if cs is not None:
        b_list = cs.get("bullish") or []
        s_list = cs.get("bearish") or []
        if b_list or s_list:
            cs_parts = []
            if b_list:
                names = "、".join(_clean_for_speech(x.get("name", "")) for x in b_list[:3])
                suffix = f"など{len(b_list)}社" if len(b_list) > 3 else f"の{len(b_list)}社"
                cs_parts.append(f"強気サインが{names}{suffix}")
            if s_list:
                names = "、".join(_clean_for_speech(x.get("name", "")) for x in s_list[:2])
                suffix = f"など{len(s_list)}社" if len(s_list) > 2 else f"の{len(s_list)}社"
                cs_parts.append(f"警戒サインが{names}{suffix}")
            parts.append("東証プライム主要100銘柄で本日新たに王道サインを達成したのは、" + "、".join(cs_parts) + "です。")
        else:
            parts.append("東証プライム主要100銘柄で本日新たに王道サインを達成した企業はありませんでした。")

    outlook = market_pulse.get("outlook_text") or ""
    if outlook:
        first_two = [_clean_for_speech(ln) for ln in outlook.splitlines() if ln.strip()][:2]
        for ln in first_two:
            if ln:
                parts.append(ln if ln.endswith("。") else ln + "。")

    parts.append("以上、本日のシンプル市場ブリーフィングでした。")
    return " ".join(parts)


def collect_market_pulse(
    target_date=None,
    prices_dir=DEFAULT_PRICES_DIR,
    fetch_online=True,
    trusted_feed=None,
    api_key="",
    nikkei_summary=None,
):
    """市場温度計・先行指標・セクター4分野・情勢見通しを一括収集して辞書で返す。"""
    nk = nikkei_summary if nikkei_summary is not None else load_nikkei_summary(
        prices_dir=prices_dir, target_date=target_date, fetch_online=fetch_online
    )
    global_ind = fetch_us_and_leading_indicators(fetch_online=fetch_online)
    fear_greed = fetch_fear_and_greed(global_ind=global_ind, nikkei_summary=nk, fetch_online=fetch_online)
    sector_rot = compute_sector_rotation(
        prices_dir=prices_dir,
        target_date=target_date,
        trading_dates_set=nk.get("trading_dates_set") or None,
        fetch_online=fetch_online,
    )
    jp_fear_greed = compute_japan_fear_and_greed(
        nikkei_summary=nk,
        sector_rot=sector_rot,
        prices_dir=prices_dir,
        target_date=target_date,
        trading_dates_set=nk.get("trading_dates_set") or None,
        fetch_online=fetch_online,
    )
    macro_news = fetch_macro_news_headlines(limit=5) if fetch_online else []

    # JSONシリアライズ可能にするため trading_dates_set は除外したコピーを格納
    nk_clean = {k: v for k, v in nk.items() if k != "trading_dates_set"}
    is_caution = (nk_clean.get("is_above_ma200") is False)

    pulse = {
        "data_date": nk_clean.get("date") or (target_date or ""),
        "nikkei": nk_clean,
        "risk_gate_mode": "CAUTION_OBSERVE_ONLY" if is_caution else "NORMAL",
        "japan_fear_greed": jp_fear_greed,
        "fear_greed": fear_greed,
        "global": global_ind,
        "sector_rotation": sector_rot,
        "macro_news": macro_news,
    }
    pulse["outlook_text"] = generate_market_outlook(pulse, trusted_feed=trusted_feed, api_key=api_key)
    return pulse
