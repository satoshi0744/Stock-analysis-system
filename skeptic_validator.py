"""
Stock-analysis-system 独立Skeptic検証スクリプト（本番非影響・標準ライブラリ完結）。

設計方針（docs/skeptic_validation_and_v3_plan.md および独立Skeptic監査反映版）:
1. 外部ライブラリに依存せず、Python標準ライブラリのみで data/prices/*.csv（100銘柄+日経平均）を高速検証する。
2. 現行本番 scanner.py / technical_calc.py / risk_reward.py の「純テクニカルA群（v2）」判定を忠実に再現する。
   ※二視点AI審査は過去再現不可（再現すると未来リーク）のため、本ツールは純テクニカルA群の客観検証とする。
3. 以下の厳格なSkepticルール（Plain-code強制）を適用する:
   - 東証休場日ゴースト行除去: N225営業日外かつ Volume==0（または Volume==0 かつ O==H==L==C）の行を除外
   - エントリー: シグナル日 t の翌営業日 t+1 の始値（Next Open）
   - 前提崩れガード: 翌朝始値が既に Open <= sl_price または Open >= tp_price の場合は見送り（ノーエントリー）
   - 取引コスト: 往復 30 bps（0.30%）を標準とし、20 bps 感度分析も併記
   - ギャップダウンSL約定: 保有中に Open <= sl_price なら min(Open, sl_price)（始値約定）で保守計上
   - 同日SL/TP同時ヒット: 保守的にSL優先。TP側ギャップアップは保守的に tp_price 扱い
   - 同一銘柄重複防止: 保有期間中（決済日まで）の同一銘柄再シグナルは除外（境界パージ後に更新しIS/OOS独立維持）
   - 共通カレンダー日付での一律70/30分割（IS/OOS）＋ IS期末の境界跨ぎポジションをパージ
   - 日経平均（N225.csv）の同一保有期間リターンとの超過リターン（SL_GAP決済時はN225始値、通常時は終値で比較）
   - 統計検定: トレード単位 t値、日次イベント平均リターン（daily_avg）、および保有期間重複の自己相関を補正した
     Newey-West（HAC）日次補正 t値（nw_daily_t_stat）を算出
   - 実戦ベース最大ドローダウン: 同時保有上限5枠（1枠20%配分＝レバレッジ100%上限）の日次マーク・トゥ・マーケット資産曲線で算出
   - 本番一致検証: A群だけでなく scan_b を含む全銘柄の RSI / vol_ratio / SL / TP / RR / pullback_from_h10_pct を誤差照合
   - デフォルト REJECT ゲート判定
"""
import argparse
import csv
import json
import math
import os
import sys
from collections import defaultdict
from datetime import datetime

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PRICES_DIR = os.path.join(BASE_DIR, "data", "prices")
DEFAULT_HISTORY_DIR = os.path.join(BASE_DIR, "public", "history")

# scanner.py と同一の東証プライム中核100銘柄ユニバース
SCAN_UNIVERSE = {
    "7203": "トヨタ自動車", "6758": "ソニーG", "8306": "三菱UFJ", "9984": "ソフトバンクG", "6861": "キーエンス",
    "8035": "東エレク", "9432": "NTT", "8058": "三菱商事", "7974": "任天堂", "6146": "ディスコ",
    "4063": "信越化学", "8411": "みずほ", "8316": "三井住友", "6920": "レーザーテック", "4568": "第一三共",
    "6857": "アドバンテスト", "7011": "三菱重工", "6098": "リクルート", "6501": "日立", "8002": "丸紅",
    "8031": "三井物産", "4502": "武田薬品", "3382": "セブン&アイ", "4519": "中外製薬", "6902": "デンソー",
    "8766": "東京海上", "8053": "住友商事", "9433": "KDDI", "6702": "富士通", "5108": "ブリヂストン",
    "6503": "三菱電機", "6981": "村田製作所", "4543": "テルモ", "4503": "アステラス", "4901": "富士フイルム",
    "8591": "オリックス", "2914": "JT", "9022": "JR東海", "6954": "ファナック", "7741": "HOYA",
    "8801": "三井不動産", "1925": "大和ハウス", "2502": "アサヒ", "6752": "パナソニック", "6723": "ルネサス",
    "9020": "JR東日本", "8802": "三菱地所", "7267": "ホンダ", "6301": "コマツ", "4452": "花王",
    "7269": "スズキ", "5020": "ENEOS", "1928": "積水ハウス", "8604": "野村HD", "9101": "日本郵船",
    "3402": "東レ", "6594": "ニデック", "2802": "味の素", "7201": "日産自動車", "9104": "商船三井",
    "5401": "日本製鉄", "6971": "京セラ", "7751": "キヤノン", "6645": "オムロン", "7309": "シマノ",
    "3407": "旭化成", "4911": "資生堂", "9202": "ANA", "9735": "セコム", "9009": "京成電鉄",
    "7270": "SUBARU", "1801": "大成建設", "6367": "ダイキン", "5802": "住友電工", "2503": "キリン",
    "5713": "住友鉱山", "8725": "MS&AD", "3281": "GLP", "9021": "JR西日本", "8309": "三井住友トラスト",
    "2413": "エムスリー", "1802": "大林組", "8267": "イオン", "4523": "エーザイ", "1812": "鹿島建設",
    "5332": "TOTO", "1911": "住友林業", "4507": "塩野義製薬", "8795": "T&D", "9434": "ソフトバンク",
    "8630": "SOMPO", "3092": "ZOZO", "4704": "トレンドマイクロ", "7012": "川崎重工", "6762": "TDK",
    "6506": "安川電機", "8252": "丸井", "4188": "三菱ケミカル", "4661": "OLC", "7259": "アイシン",
}


def load_csv_series(csv_path, trading_dates_set=None):
    """
    CSVから (date, open, high, low, close, volume) の昇順リストと健全性統計を返す。
    trading_dates_set（N225の営業日集合）が渡された場合、東証休場日のゴースト行
    （営業日外かつ Volume==0、または Volume==0 かつ O==H==L==C）を自動除外する。
    """
    rows = []
    bad_rows = 0
    ghost_rows = 0
    jump_rows = 0
    if not os.path.exists(csv_path):
        return rows, {"bad_rows": 0, "ghost_rows": 0, "jump_rows": 0, "missing": True}
    with open(csv_path, "r", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        next(reader, None)
        for parts in reader:
            if len(parts) < 6:
                bad_rows += 1
                continue
            d = parts[0][:10]
            try:
                o = float(parts[1])
                h = float(parts[2])
                l = float(parts[3])
                c = float(parts[4])
                v = float(parts[5])
            except ValueError:
                bad_rows += 1
                continue
            if o <= 0 or h <= 0 or l <= 0 or c <= 0 or v < 0:
                bad_rows += 1
                continue
            # 東証休場日ゴースト行ガード（前日終値コピーの出来高0祝日行を除外）
            is_flat_zero_vol = (v == 0.0 and o == h == l == c)
            is_non_trading_zero_vol = (trading_dates_set is not None and d not in trading_dates_set and v == 0.0)
            if is_non_trading_zero_vol or is_flat_zero_vol:
                ghost_rows += 1
                continue
            rows.append((d, o, h, l, c, v))
    rows.sort(key=lambda x: x[0])
    dedup = {}
    for r in rows:
        dedup[r[0]] = r
    rows = [dedup[k] for k in sorted(dedup.keys())]
    for i in range(1, len(rows)):
        prev_c = rows[i - 1][4]
        cur_c = rows[i][4]
        if prev_c > 0 and abs(cur_c - prev_c) / prev_c > 0.30:
            jump_rows += 1
    return rows, {"bad_rows": bad_rows, "ghost_rows": ghost_rows, "jump_rows": jump_rows, "missing": False}


def compute_indicators(rows):
    """本番 scanner.py / technical_calc.py / risk_reward.py と完全同一の数式で指標算出。"""
    n = len(rows)
    dates = [r[0] for r in rows]
    opens = [r[1] for r in rows]
    highs = [r[2] for r in rows]
    lows = [r[3] for r in rows]
    closes = [r[4] for r in rows]
    vols = [r[5] for r in rows]

    ma25 = [None] * n
    ma75 = [None] * n
    ma200 = [None] * n
    high_20 = [None] * n
    vol_avg20 = [None] * n
    rsi = [None] * n
    ema20 = [None] * n
    adx = [None] * n
    plus_di = [None] * n
    minus_di = [None] * n
    atr14 = [None] * n

    c_prefix = [0.0] * (n + 1)
    v_prefix = [0.0] * (n + 1)
    for i in range(n):
        c_prefix[i + 1] = c_prefix[i] + closes[i]
        v_prefix[i + 1] = v_prefix[i] + vols[i]
        if i >= 24:
            ma25[i] = (c_prefix[i + 1] - c_prefix[i - 24]) / 25.0
        if i >= 74:
            ma75[i] = (c_prefix[i + 1] - c_prefix[i - 74]) / 75.0
        if i >= 199:
            ma200[i] = (c_prefix[i + 1] - c_prefix[i - 199]) / 200.0
        if i >= 20:
            high_20[i] = max(highs[i - 20 : i])
            vol_avg20[i] = (v_prefix[i] - v_prefix[i - 20]) / 20.0

    # Wilder RSI(14)（scanner.py L345-351 と完全一致）
    alpha14 = 1.0 / 14.0
    ema_gain = 0.0
    ema_loss = 0.0
    for i in range(n):
        if i == 0:
            ema_gain = 0.0
            ema_loss = 0.0
        else:
            d = closes[i] - closes[i - 1]
            g = d if d > 0 else 0.0
            l = -d if d < 0 else 0.0
            ema_gain = alpha14 * g + (1.0 - alpha14) * ema_gain
            ema_loss = alpha14 * l + (1.0 - alpha14) * ema_loss
        if ema_loss == 0.0:
            rsi[i] = 100.0 if ema_gain > 0.0 else None
        else:
            rs = ema_gain / ema_loss
            rsi[i] = 100.0 - (100.0 / (1.0 + rs))

    # EMA20（technical_calc.py L82 と完全一致: span=20, adjust=False）
    alpha20 = 2.0 / 21.0
    for i in range(n):
        ema20[i] = closes[0] if i == 0 else (alpha20 * closes[i] + (1.0 - alpha20) * ema20[i - 1])

    # TR, ATR14（risk_reward.py L99-105）, Wilder ADX/+DI/-DI（technical_calc.py L55-86）
    tr_s = 0.0
    pdm_s = 0.0
    mdm_s = 0.0
    adx_val = None
    tr_prefix = [0.0] * (n + 1)

    for i in range(n):
        if i == 0:
            tr = highs[0] - lows[0]
            tr_s = tr
            pdm_s = 0.0
            mdm_s = 0.0
        else:
            tr = max(
                highs[i] - lows[i],
                abs(highs[i] - closes[i - 1]),
                abs(lows[i] - closes[i - 1]),
            )
            up_move = highs[i] - highs[i - 1]
            down_move = lows[i - 1] - lows[i]
            pdm = up_move if (up_move > down_move and up_move > 0.0) else 0.0
            mdm = down_move if (down_move > up_move and down_move > 0.0) else 0.0
            tr_s = alpha14 * tr + (1.0 - alpha14) * tr_s
            pdm_s = alpha14 * pdm + (1.0 - alpha14) * pdm_s
            mdm_s = alpha14 * mdm + (1.0 - alpha14) * mdm_s

        tr_prefix[i + 1] = tr_prefix[i] + tr
        if i >= 13:
            atr14[i] = (tr_prefix[i + 1] - tr_prefix[i - 13]) / 14.0

        pdi = (pdm_s / tr_s * 100.0) if tr_s > 0.0 else None
        mdi = (mdm_s / tr_s * 100.0) if tr_s > 0.0 else None
        plus_di[i] = pdi
        minus_di[i] = mdi
        if pdi is not None and mdi is not None and (pdi + mdi) > 0.0:
            dx = abs(pdi - mdi) / (pdi + mdi) * 100.0
            adx_val = dx if adx_val is None else (alpha14 * dx + (1.0 - alpha14) * adx_val)
        adx[i] = adx_val

    return {
        "dates": dates, "opens": opens, "highs": highs, "lows": lows, "closes": closes, "vols": vols,
        "ma25": ma25, "ma75": ma75, "ma200": ma200, "high_20": high_20, "vol_avg20": vol_avg20,
        "rsi": rsi, "ema20": ema20, "adx": adx, "plus_di": plus_di, "minus_di": minus_di, "atr14": atr14,
    }


def compute_snapshot_metrics(ind, i, config=None):
    """
    指定インデックス i における本番 scanner.py v2（または仮説検証用 config 指定）の
    指標・SL/TP/RR・A/B判定スナップショットを返す。
    本番履歴（scan_a / scan_b）との数値一致テストにも直接利用する（config=None で完全現行v2）。
    """
    cfg = config or {}
    if i < 199:
        return None
    v_avg = ind["vol_avg20"][i]
    if v_avg is None or v_avg <= 0.0:
        return None
    rsi_raw = ind["rsi"][i]
    ma25 = ind["ma25"][i]
    ma75 = ind["ma75"][i]
    ma200 = ind["ma200"][i]
    if rsi_raw is None or ma25 is None or ma75 is None or ma200 is None:
        return None

    o = ind["opens"][i]
    h = ind["highs"][i]
    l = ind["lows"][i]
    c = ind["closes"][i]
    v = ind["vols"][i]
    prev_h = ind["highs"][i - 1]

    vol_ratio = v / v_avg
    rsi_val = round(rsi_raw, 1)

    # 1. ホーリー・グレイル（20日EMA押し目）判定（technical_calc.py L117-123）
    adx_v = ind["adx"][i]
    pdi_v = ind["plus_di"][i]
    mdi_v = ind["minus_di"][i]
    ema20_v = ind["ema20"][i]
    is_holy_grail = False
    adx_min = float(cfg.get("grail_adx_min", 25.0))
    if adx_v is not None and pdi_v is not None and mdi_v is not None and ema20_v is not None:
        is_strong_uptrend = (adx_v >= adx_min) and (pdi_v > mdi_v)
        touched_ema20 = any(ind["lows"][k] <= ind["ema20"][k] * 1.01 for k in range(max(0, i - 2), i + 1))
        is_bouncing = (c >= ema20_v * 0.985) and (c > o or c > prev_h)
        is_holy_grail = bool(is_strong_uptrend and touched_ema20 and is_bouncing)

    # 2. N字ロールリバーサル判定（scan_b 再現一致確認用）
    is_n_pattern = False
    if i >= 18:
        w_start = max(0, i - 59) if (i + 1) >= 63 else 0
        w_end = i - 2  # iloc[:-3] は末尾3本除く -> index 0..i-3 (python slice [w_start : i-2])
        if w_end - w_start >= 15:
            prior_res = max(ind["highs"][w_start:w_end])
            recent_h = ind["highs"][max(0, i - 9) : i + 1]
            recent_l = ind["lows"][max(0, i - 2) : i + 1]
            has_broken_out = any(xh > prior_res * 1.01 for xh in recent_h)
            touched_support = any(abs(xl - prior_res) / prior_res <= 0.025 for xl in recent_l)
            is_support_rebound = (c >= prior_res * 0.99) and (c > o)
            is_n_pattern = bool(has_broken_out and touched_support and is_support_rebound)

    # 3. 押し目拾い型・底打ち確認型
    is_bull_candle = c > o
    ma75_sup = (l <= ma75 * 1.03) and (c > ma75)
    ma200_sup = (l <= ma200 * 1.03) and (c > ma200)
    is_pullback = (ma75_sup or ma200_sup) and is_bull_candle
    is_reversal = (rsi_val <= 30.0) and (c < ma25 * 0.95) and (c > o) and (vol_ratio >= 1.5)

    # 本番 scanner.py L291 の候補入口条件
    in_scan = bool(vol_ratio >= 1.5 or is_holy_grail or is_n_pattern or (is_pullback and vol_ratio >= 1.2))
    if not in_scan:
        return None

    # 4. ローソク足ダマシ判定（risk_reward.py L31-56）
    tr = h - l
    body = abs(c - o)
    upper_wick = h - max(o, c)
    upper_wick_ratio = (upper_wick / tr) if tr > 0.0 else 0.0
    is_pure_bull = c > o
    is_bearish = c < o
    is_trap = (
        is_bearish
        or (upper_wick_ratio >= 0.40)
        or (tr > 0.0 and upper_wick > body * 1.5 and upper_wick_ratio >= 0.35)
    )
    not_trap = not is_trap

    # 5. リスクリワード（SL / TP）算出（risk_reward.py L96-170 + 仮説検証パラメータ）
    atr_mult = float(cfg.get("sl_atr_mult", 2.5))
    sl_min_pct = float(cfg.get("sl_min_pct", 5.0))
    sl_max_pct = float(cfg.get("sl_max_pct", 10.0))
    tp_rr_mult = float(cfg.get("tp_rr_mult", 2.0))

    atr_v = ind["atr14"][i]
    if atr_v is None or atr_v <= 0.0:
        atr_v = c * 0.025
    recent_10_low = min(ind["lows"][max(0, i - 9) : i + 1])
    atr_sl = c - (atr_v * atr_mult)
    sl_price = atr_sl if atr_sl <= recent_10_low else recent_10_low
    risk_amount = c - sl_price
    risk_pct = (risk_amount / c) * 100.0
    if risk_amount <= 0.0 or risk_pct < sl_min_pct:
        sl_price = c * (1.0 - sl_min_pct / 100.0)
        risk_amount = c - sl_price
    elif risk_pct > sl_max_pct:
        sl_price = c * (1.0 - sl_max_pct / 100.0)
        risk_amount = c - sl_price

    high_60 = max(ind["highs"][max(0, i - 59) : i + 1])
    high_120 = max(ind["highs"][max(0, i - 119) : i + 1])
    if (high_60 - c) >= (risk_amount * 1.5):
        tp_price = high_60
    elif (high_120 - c) >= (risk_amount * 1.5):
        tp_price = high_120
    else:
        tp_price = c + (risk_amount * tp_rr_mult)

    reward_amount = tp_price - c
    rr_ratio = round(reward_amount / risk_amount, 2) if risk_amount > 0.0 else 0.0
    sl_price = round(sl_price, 1)
    tp_price = round(tp_price, 1)

    # 6. A群厳格条件（scanner.py L383-396 + 仮説検証パラメータ）
    price_int = int(c)
    is_above_ma200 = price_int > ma200
    h20 = ind["high_20"][i]
    is_breakout = (c > h20) if h20 is not None else False
    high_10_prev = max(ind["highs"][max(0, i - 10) : i])
    pullback_from_h10_pct = ((high_10_prev - c) / high_10_prev * 100.0) if high_10_prev > 0.0 else 0.0

    good_rr = rr_ratio >= float(cfg.get("min_rr", 1.2))
    has_pullback_room = pullback_from_h10_pct >= float(cfg.get("min_pullback_pct", 2.0))

    allow_pullback = cfg.get("allow_pullback", True)
    allow_grail = cfg.get("allow_grail", True)
    allow_reversal = cfg.get("allow_reversal", True)
    pb_vol_min = float(cfg.get("pullback_vol_min", 1.2))
    pb_rsi_max = float(cfg.get("pullback_rsi_max", 60.0))
    gr_vol_min = float(cfg.get("grail_vol_min", 1.0))
    gr_rsi_max = float(cfg.get("grail_rsi_max", 65.0))
    rev_require_above_ma200 = bool(cfg.get("reversal_require_above_ma200", False))

    is_pullback_a = (
        allow_pullback and is_pullback and (vol_ratio >= pb_vol_min) and is_above_ma200
        and is_pure_bull and not_trap and good_rr
        and (rsi_val < pb_rsi_max) and (not is_breakout) and has_pullback_room
    )
    is_grail_a = (
        allow_grail and is_holy_grail and (vol_ratio >= gr_vol_min) and is_above_ma200
        and is_pure_bull and not_trap and good_rr
        and (rsi_val < gr_rsi_max) and (not is_breakout) and has_pullback_room
    )
    is_reversal_a = (
        allow_reversal and is_reversal and is_pure_bull and not_trap
        and (is_above_ma200 if rev_require_above_ma200 else True)
    )

    group = "A" if (is_pullback_a or is_grail_a or is_reversal_a) else "B"
    if cfg.get("priority_order") == "GRAIL_FIRST":
        if is_grail_a:
            pattern = "HOLY_GRAIL"
        elif is_pullback_a:
            pattern = "PULLBACK"
        elif is_reversal_a:
            pattern = "REVERSAL"
        else:
            pattern = "B_OTHER"
    else:
        if is_reversal_a:
            pattern = "REVERSAL"
        elif is_grail_a:
            pattern = "HOLY_GRAIL"
        elif is_pullback_a:
            pattern = "PULLBACK"
        else:
            pattern = "B_OTHER"

    return {
        "group": group,
        "pattern": pattern,
        "sl_price": sl_price,
        "tp_price": tp_price,
        "rr_ratio": rr_ratio,
        "rsi": rsi_val,
        "vol_ratio": round(vol_ratio, 1),
        "pullback_from_h10_pct": round(pullback_from_h10_pct, 2),
        "signal_close": c,
    }


def evaluate_signal_v2(ind, i, config=None):
    """A群（v2または仮説設定）に該当する場合のみスナップショットを返す。"""
    snap = compute_snapshot_metrics(ind, i, config=config)
    if snap is None or snap["group"] != "A":
        return None
    return snap


def build_nikkei_context(prices_dir):
    """N225.csv を読み込み、営業日集合・200日線上下判定・70/30共通分割日を返す。"""
    nk_path = os.path.join(prices_dir, "N225.csv")
    rows, health = load_csv_series(nk_path, trading_dates_set=None)
    if len(rows) < 250:
        raise RuntimeError(f"N225.csv のデータが不足しています ({len(rows)}行)")
    ind = compute_indicators(rows)
    date_to_idx = {d: idx for idx, d in enumerate(ind["dates"])}
    trading_dates_set = set(ind["dates"])
    regime_above_200 = {}
    valid_dates = []
    for idx, d in enumerate(ind["dates"]):
        if ind["ma200"][idx] is not None:
            regime_above_200[d] = bool(ind["closes"][idx] > ind["ma200"][idx])
            valid_dates.append(d)
    split_idx = int(len(valid_dates) * 0.70)
    split_date = valid_dates[split_idx]
    return {
        "rows": rows,
        "ind": ind,
        "date_to_idx": date_to_idx,
        "trading_dates_set": trading_dates_set,
        "regime_above_200": regime_above_200,
        "valid_dates": valid_dates,
        "split_date": split_date,
        "health": health,
    }


def calc_benchmark_return(nk_ctx, entry_date, exit_date, exit_reason="TIME_20D"):
    """
    同一の保有期間における日経平均リターン(%)を返す。
    SL_GAP / SL_CLOSE_NEXT_OPEN（始値約定）の場合は N225 側も exit_date の始値（Open）で比較し時刻差を抑える。
    """
    d2i = nk_ctx["date_to_idx"]
    if entry_date not in d2i or exit_date not in d2i:
        return None
    ei = d2i[entry_date]
    xi = d2i[exit_date]
    o = nk_ctx["ind"]["opens"][ei]
    c = nk_ctx["ind"]["opens"][xi] if exit_reason in ("SL_GAP", "SL_CLOSE_NEXT_OPEN") else nk_ctx["ind"]["closes"][xi]
    if o <= 0.0:
        return None
    return (c - o) / o * 100.0


def preload_universe_data(prices_dir, nk_ctx):
    """複数仮説の高速比較用に全100銘柄の指標・価格マップを一度だけ事前ロードする。"""
    trading_set = nk_ctx["trading_dates_set"]
    cache = {}
    price_maps = {}
    health_totals = {"tickers_loaded": 0, "bad_rows_total": 0, "ghost_rows_removed": 0, "jump_rows_total": 0}
    for code in sorted(SCAN_UNIVERSE.keys()):
        csv_path = os.path.join(prices_dir, f"{code}.csv")
        rows, health = load_csv_series(csv_path, trading_dates_set=trading_set)
        health_totals["bad_rows_total"] += health["bad_rows"]
        health_totals["ghost_rows_removed"] += health["ghost_rows"]
        health_totals["jump_rows_total"] += health["jump_rows"]
        if len(rows) < 225:
            continue
        health_totals["tickers_loaded"] += 1
        ind = compute_indicators(rows)
        cache[code] = (rows, ind)
        price_maps[code] = {r[0]: (r[1], r[4]) for r in rows}
    return cache, price_maps, health_totals


def simulate_trades(prices_dir, nk_ctx, settlement_mode="SLTP_20D", cost_bps=30.0, config=None, preloaded=None):
    """全100銘柄について独立バックテストを実行し、トレード一覧・日次価格辞書・診断情報を返す。"""
    cfg = config or {}
    cost_pct = cost_bps / 100.0
    hold_days = {"SLTP_20D": 20, "SLTP_CLOSE_20D": 20, "HOLD_5D": 5, "HOLD_10D": 10, "HOLD_20D": 20}[settlement_mode]

    if preloaded is not None:
        cache, price_maps, health_totals = preloaded
    else:
        cache, price_maps, health_totals = preload_universe_data(prices_dir, nk_ctx)

    trades = []
    diagnostics = {
        "tickers_loaded": health_totals["tickers_loaded"],
        "bad_rows_total": health_totals["bad_rows_total"],
        "ghost_rows_removed": health_totals["ghost_rows_removed"],
        "jump_rows_total": health_totals["jump_rows_total"],
        "raw_signals": 0,
        "skipped_regime": 0,
        "skipped_cooldown": 0,
        "skipped_gap_invalid": 0,
        "skipped_no_future": 0,
        "purged_boundary": 0,
        "gap_down_sl_fills": 0,
        "bench_missing_count": 0,
    }
    split_date = nk_ctx["split_date"]
    require_nk_above_200 = bool(cfg.get("require_nk_above_200", False))

    for code in sorted(cache.keys()):
        rows, ind = cache[code]
        n = len(rows)
        cooldown_until_idx = -1
        for i in range(199, n - 1):
            sig = evaluate_signal_v2(ind, i, config=cfg)
            if sig is None:
                continue
            diagnostics["raw_signals"] += 1

            sig_date = ind["dates"][i]
            nk_above_200 = nk_ctx["regime_above_200"].get(sig_date, None)
            if require_nk_above_200 and (nk_above_200 is not True):
                diagnostics["skipped_regime"] += 1
                continue

            if i <= cooldown_until_idx:
                diagnostics["skipped_cooldown"] += 1
                continue

            entry_idx = i + 1
            if entry_idx >= n:
                diagnostics["skipped_no_future"] += 1
                continue

            entry_open = ind["opens"][entry_idx]
            sl_p = sig["sl_price"]
            tp_p = sig["tp_price"]

            if settlement_mode in ("SLTP_20D", "SLTP_CLOSE_20D"):
                disable_tp_entry = bool(cfg.get("disable_tp", False))
                if entry_open <= sl_p or ((not disable_tp_entry) and entry_open >= tp_p):
                    diagnostics["skipped_gap_invalid"] += 1
                    continue

            if settlement_mode == "SLTP_20D":
                max_exit_idx = i + hold_days
                if max_exit_idx >= n:
                    diagnostics["skipped_no_future"] += 1
                    continue
                disable_tp = bool(cfg.get("disable_tp", False))
                exit_idx = max_exit_idx
                exit_price = ind["closes"][max_exit_idx]
                exit_reason = "TIME_20D"
                for j in range(entry_idx, max_exit_idx + 1):
                    day_o = ind["opens"][j]
                    day_h = ind["highs"][j]
                    day_l = ind["lows"][j]
                    if j > entry_idx and day_o <= sl_p:
                        exit_idx = j
                        exit_price = min(day_o, sl_p)
                        exit_reason = "SL_GAP"
                        diagnostics["gap_down_sl_fills"] += 1
                        break
                    if day_l <= sl_p:
                        exit_idx = j
                        exit_price = sl_p
                        exit_reason = "SL"
                        break
                    if (not disable_tp) and day_h >= tp_p:
                        exit_idx = j
                        exit_price = tp_p
                        exit_reason = "TP"
                        break
            elif settlement_mode == "SLTP_CLOSE_20D":
                # 終値ベースSL（引けでSL割れ確認→翌営業日始値で成行撤退、未来リークなし・日中監視不要）
                max_exit_idx = i + hold_days
                if max_exit_idx >= n:
                    diagnostics["skipped_no_future"] += 1
                    continue
                disable_tp_close = bool(cfg.get("disable_tp", False))
                exit_idx = max_exit_idx
                exit_price = ind["closes"][max_exit_idx]
                exit_reason = "TIME_20D"
                for j in range(entry_idx, max_exit_idx + 1):
                    day_h = ind["highs"][j]
                    day_c = ind["closes"][j]
                    # 終値SL割れ優先チェック（同日TP到達より保守的にSL確認を優先）
                    if day_c <= sl_p:
                        if j + 1 <= max_exit_idx:
                            exit_idx = j + 1
                            exit_price = ind["opens"][j + 1]
                            exit_reason = "SL_CLOSE_NEXT_OPEN"
                        else:
                            exit_idx = j
                            exit_price = day_c
                            exit_reason = "SL_CLOSE_FINAL"
                        break
                    if (not disable_tp_close) and day_h >= tp_p:
                        exit_idx = j
                        exit_price = tp_p
                        exit_reason = "TP"
                        break
            else:
                exit_idx = i + hold_days
                if exit_idx >= n:
                    diagnostics["skipped_no_future"] += 1
                    continue
                exit_price = ind["closes"][exit_idx]
                exit_reason = settlement_mode

            entry_date = ind["dates"][entry_idx]
            exit_date = ind["dates"][exit_idx]

            # 共通分割日の境界跨ぎパージ（パージ後にクールダウン更新することでIS/OOS独立性を維持）
            if sig_date <= split_date and exit_date > split_date:
                diagnostics["purged_boundary"] += 1
                continue

            # daily_top_k 指定時は日次クロスセクション選定で実際に採用された銘柄のみクールダウン更新する
            if cfg.get("daily_top_k") is None:
                cooldown_until_idx = exit_idx

            bucket = "IS" if sig_date <= split_date else "OOS"
            gross_ret = (exit_price - entry_open) / entry_open * 100.0
            net_ret = gross_ret - cost_pct
            bench_ret = calc_benchmark_return(nk_ctx, entry_date, exit_date, exit_reason=exit_reason)
            if bench_ret is None:
                diagnostics["bench_missing_count"] += 1
            excess_ret = (net_ret - bench_ret) if bench_ret is not None else None

            trades.append({
                "code": code,
                "sig_idx": i,
                "exit_idx": exit_idx,
                "sig_date": sig_date,
                "entry_date": entry_date,
                "exit_date": exit_date,
                "bucket": bucket,
                "pattern": sig["pattern"],
                "vol_ratio": sig["vol_ratio"],
                "rsi": sig["rsi"],
                "nk_above_200": nk_above_200,
                "entry_open": entry_open,
                "exit_price": exit_price,
                "exit_reason": exit_reason,
                "gross_ret": gross_ret,
                "net_ret": net_ret,
                "bench_ret": bench_ret,
                "excess_ret": excess_ret,
            })

    # 同日エントリーの並び順制御（一推し選定・5枠配分優先度の比較用）
    rank_mode = cfg.get("rank_mode", "CODE")
    if rank_mode in ("GRAIL_FIRST", "REVERSAL_FIRST"):
        prio_map = (
            {"HOLY_GRAIL": 3, "PULLBACK": 2, "REVERSAL": 1}
            if rank_mode == "GRAIL_FIRST"
            else {"REVERSAL": 3, "HOLY_GRAIL": 2, "PULLBACK": 1}
        )
        trades.sort(key=lambda x: (x["entry_date"], -prio_map.get(x["pattern"], 0), -x["vol_ratio"], x["rsi"], x["code"]))
    else:
        trades.sort(key=lambda x: (x["entry_date"], x["code"]))

    # 1日あたり最大エントリー数制限（日次クロスセクション順で採用された銘柄のみクールダウン更新）
    daily_top_k = cfg.get("daily_top_k")
    if daily_top_k is not None:
        filtered = []
        per_day = defaultdict(int)
        cooldown_by_code = defaultdict(lambda: -1)
        for t in trades:
            code = t["code"]
            if t["sig_idx"] <= cooldown_by_code[code]:
                diagnostics["skipped_cooldown"] += 1
                continue
            if per_day[t["entry_date"]] < int(daily_top_k):
                filtered.append(t)
                per_day[t["entry_date"]] += 1
                cooldown_by_code[code] = t["exit_idx"]
        trades = filtered

    return trades, price_maps, diagnostics


def _newey_west_t_stat(series, max_lag):
    """Bartlett カーネルによる Newey-West（HAC）自己相関頑健 t値を算出する。"""
    n = len(series)
    if n < 2:
        return 0.0
    mean = sum(series) / n
    centered = [x - mean for x in series]
    # ラグ0（自己分散）
    gamma0 = sum(x * x for x in centered) / n
    lrv = gamma0
    lag = min(max(0, max_lag), n - 1)
    for k in range(1, lag + 1):
        weight = 1.0 - (k / (lag + 1.0))
        gamma_k = sum(centered[t] * centered[t - k] for t in range(k, n)) / n
        lrv += 2.0 * weight * gamma_k
    if lrv <= 0.0:
        return 0.0
    se = math.sqrt(lrv / n)
    return mean / se if se > 0.0 else 0.0


def _compute_mtm_max_dd(trades, price_maps, calendar_dates, max_slots=5, cost_bps=30.0):
    """
    実戦ベースの日次マーク・トゥ・マーケット（MTM）資産曲線で最大ドローダウン(%)を算出する。
    ルール: 最大同時保有 max_slots 枠（各枠 1/max_slots ＝ 5枠なら1枠20%、合計レバレッジ100%上限）。
    """
    if not trades or not calendar_dates:
        return 0.0, 0
    cost_rate = cost_bps / 10000.0
    by_entry = defaultdict(list)
    for t in trades:
        by_entry[t["entry_date"]].append(t)

    min_d = trades[0]["entry_date"]
    max_d = max(t["exit_date"] for t in trades)
    active_cal = [d for d in calendar_dates if min_d <= d <= max_d]

    cash = 1.0
    positions = []  # [{"trade": t, "shares": float, "last_price": float}]
    peak = 1.0
    max_dd = 0.0
    peak_slots = 0

    for d in active_cal:
        # 1. 新規エントリー（空き枠分のみ採用、1枠=現総資産/max_slots を上限とし現金不足時はある分）
        if d in by_entry:
            cur_equity = cash + sum(p["shares"] * p["last_price"] for p in positions)
            slot_budget = cur_equity / max_slots
            for t in by_entry[d]:
                if len(positions) >= max_slots:
                    break
                alloc = min(cash, slot_budget)
                if alloc <= 1e-9:
                    break
                entry_p = t["entry_open"]
                # 往復コストの半分を入口で反映
                shares = (alloc * (1.0 - cost_rate * 0.5)) / entry_p
                cash -= alloc
                positions.append({"trade": t, "shares": shares, "last_price": entry_p})
            if len(positions) > peak_slots:
                peak_slots = len(positions)

        # 2. 当日決済および日次終値MTM評価
        still_open = []
        for p in positions:
            t = p["trade"]
            if t["exit_date"] <= d:
                proceeds = p["shares"] * t["exit_price"] * (1.0 - cost_rate * 0.5)
                cash += proceeds
            else:
                pm = price_maps.get(t["code"], {})
                if d in pm:
                    p["last_price"] = pm[d][1]  # Close
                still_open.append(p)
        positions = still_open

        equity = cash + sum(p["shares"] * p["last_price"] for p in positions)
        if equity > peak:
            peak = equity
        dd = (equity - peak) / peak * 100.0
        if dd < max_dd:
            max_dd = dd

    return round(max_dd, 2), peak_slots


def compute_stats(trades, price_maps=None, calendar_dates=None, hold_days=20, cost_bps=30.0):
    """トレード群から勝率・平均・日次平均・PF・MTM最大DD・超過リターン・通常t値・Newey-West日次t値を算出。"""
    n = len(trades)
    if n == 0:
        return {
            "count": 0, "win_rate": 0.0, "avg_ret": 0.0, "daily_avg_ret": 0.0, "pf": 0.0,
            "max_dd_pct": 0.0, "bench_excess": 0.0, "t_stat": 0.0,
            "daily_events": 0, "naive_daily_t_stat": 0.0, "nw_daily_t_stat": 0.0,
        }

    rets = [t["net_ret"] for t in trades]
    wins = sum(1 for r in rets if r > 0.0)
    avg_ret = sum(rets) / n
    gross_profit = sum(r for r in rets if r > 0.0)
    gross_loss = abs(sum(r for r in rets if r < 0.0))
    pf = (gross_profit / gross_loss) if gross_loss > 0.0 else (99.99 if gross_profit > 0.0 else 0.0)

    if n >= 2:
        var = sum((r - avg_ret) ** 2 for r in rets) / (n - 1)
        std = math.sqrt(var)
        t_stat = (avg_ret / (std / math.sqrt(n))) if std > 0.0 else 0.0
    else:
        t_stat = 0.0

    by_day = defaultdict(list)
    for t in trades:
        by_day[t["entry_date"]].append(t["net_ret"])
    daily_means = [sum(v) / len(v) for _, v in sorted(by_day.items())]
    dn = len(daily_means)
    daily_avg = (sum(daily_means) / dn) if dn > 0 else 0.0
    if dn >= 2:
        d_var = sum((r - daily_avg) ** 2 for r in daily_means) / (dn - 1)
        d_std = math.sqrt(d_var)
        naive_daily_t = (daily_avg / (d_std / math.sqrt(dn))) if d_std > 0.0 else 0.0
        # 保有期間重複（最大hold_days営業日）の自己相関を Newey-West（lag = max(5, hold_days//2)）で補正
        nw_lag = min(max(5, hold_days // 2), dn - 1)
        nw_daily_t = _newey_west_t_stat(daily_means, nw_lag)
    else:
        naive_daily_t = 0.0
        nw_daily_t = 0.0

    max_dd = 0.0
    if price_maps is not None and calendar_dates is not None:
        max_dd, _ = _compute_mtm_max_dd(trades, price_maps, calendar_dates, max_slots=5, cost_bps=cost_bps)

    excess_list = [t["excess_ret"] for t in trades if t["excess_ret"] is not None]
    bench_excess = (sum(excess_list) / len(excess_list)) if excess_list else 0.0

    return {
        "count": n,
        "win_rate": round(wins / n * 100.0, 2),
        "avg_ret": round(avg_ret, 3),
        "daily_avg_ret": round(daily_avg, 3),
        "pf": round(pf, 2),
        "max_dd_pct": max_dd,
        "bench_excess": round(bench_excess, 3),
        "t_stat": round(t_stat, 2),
        "daily_events": dn,
        "naive_daily_t_stat": round(naive_daily_t, 2),
        "nw_daily_t_stat": round(nw_daily_t, 2),
    }


def judge_skeptic_gate(is_stats, oos_stats):
    """
    デフォルト REJECT 前提のSkeptic通過ゲート判定。
    条件:
      1. OOS件数 >= 100
      2. OOSコスト控除後平均リターン > 0 かつ PF > 1.15
      3. IS・OOSの両期間で平均リターン > 0
      4. OOS通常t値 >= 2.0 かつ Newey-West日次補正t値 >= 2.0
      5. OOS日経平均超過リターン > 0
    """
    reasons = []
    if oos_stats["count"] < 100:
        reasons.append(f"OOS件数不足({oos_stats['count']}<100)")
    if oos_stats["avg_ret"] <= 0.0:
        reasons.append(f"OOS平均リターン非プラス({oos_stats['avg_ret']:+.3f}%)")
    if oos_stats["pf"] <= 1.15:
        reasons.append(f"OOS PF不足({oos_stats['pf']:.2f}<=1.15)")
    if is_stats["avg_ret"] <= 0.0:
        reasons.append(f"IS平均リターン非プラス({is_stats['avg_ret']:+.3f}%)")
    if oos_stats["t_stat"] < 2.0:
        reasons.append(f"OOS t値不足({oos_stats['t_stat']:.2f}<2.0)")
    if oos_stats["nw_daily_t_stat"] < 2.0:
        reasons.append(f"OOS NW日次補正t値不足({oos_stats['nw_daily_t_stat']:.2f}<2.0)")
    if oos_stats["bench_excess"] <= 0.0:
        reasons.append(f"日経平均に劣後({oos_stats['bench_excess']:+.3f}%)")

    if not reasons:
        return "PASS", "全Skepticゲート通過"
    return "REJECT", " / ".join(reasons)


def verify_against_live_history(prices_dir, history_dir, nk_ctx, target_date="2026-12-28"):
    """
    本番履歴JSON（v2出力）の scan_a および scan_b 全銘柄について、
    銘柄一致だけでなく RSI / vol_ratio / SL / TP / RR / pullback_from_h10_pct の数値一致まで厳格照合する。
    """
    hpath = os.path.join(history_dir, f"{target_date}.json")
    if not os.path.exists(hpath):
        return {"ok": False, "reason": f"履歴ファイルなし: {hpath}"}
    with open(hpath, "r", encoding="utf-8") as f:
        data = json.load(f)
    sd = data.get("scan_data", data)
    live_a = {str(x.get("code", "")).replace(".T", ""): x for x in (sd.get("scan_a") or [])}
    live_b = {str(x.get("code", "")).replace(".T", ""): x for x in (sd.get("scan_b") or [])}

    sim_a = {}
    sim_b = {}
    trading_set = nk_ctx["trading_dates_set"]
    for code in sorted(SCAN_UNIVERSE.keys()):
        rows, _ = load_csv_series(os.path.join(prices_dir, f"{code}.csv"), trading_dates_set=trading_set)
        if len(rows) < 200:
            continue
        ind = compute_indicators(rows)
        if target_date not in ind["dates"]:
            continue
        idx = ind["dates"].index(target_date)
        snap = compute_snapshot_metrics(ind, idx)
        if snap is not None:
            if snap["group"] == "A":
                sim_a[code] = snap
            else:
                sim_b[code] = snap

    a_codes_ok = (sorted(live_a.keys()) == sorted(sim_a.keys()))
    b_codes_ok = (sorted(live_b.keys()) == sorted(sim_b.keys()))

    mismatches = []
    checked_metrics = 0
    for grp, live_map, sim_map in (("A", live_a, sim_a), ("B", live_b, sim_b)):
        for code, l_item in live_map.items():
            if code not in sim_map:
                mismatches.append(f"{grp}:{code} 再現欠落")
                continue
            s_item = sim_map[code]
            l_rr = l_item.get("risk_reward") or {}
            pairs = [
                ("rsi", l_item.get("rsi"), s_item["rsi"], 0.15),
                ("vol_ratio", l_item.get("vol_ratio"), s_item["vol_ratio"], 0.15),
                ("sl_price", l_rr.get("sl_price"), s_item["sl_price"], 0.2),
                ("tp_price", l_rr.get("tp_price"), s_item["tp_price"], 0.2),
                ("rr_ratio", l_rr.get("rr_ratio"), s_item["rr_ratio"], 0.02),
                ("pullback_from_h10_pct", l_item.get("pullback_from_h10_pct"), s_item["pullback_from_h10_pct"], 0.02),
            ]
            for k, lv, sv, tol in pairs:
                if lv is None:
                    continue
                checked_metrics += 1
                if abs(float(lv) - float(sv)) > tol:
                    mismatches.append(f"{grp}:{code}.{k} live={lv} != sim={sv}")

    return {
        "ok": (a_codes_ok and b_codes_ok and len(mismatches) == 0 and checked_metrics > 0),
        "target_date": target_date,
        "a_zero_note": (len(live_a) == 0),
        "live_a_codes": sorted(live_a.keys()),
        "sim_a_codes": sorted(sim_a.keys()),
        "live_b_codes": sorted(live_b.keys()),
        "sim_b_codes": sorted(sim_b.keys()),
        "checked_metrics": checked_metrics,
        "mismatches": mismatches,
    }


EXPERIMENT_SUITE = [
    {
        "trial_id": "T001",
        "hypothesis": "REVERSAL除外（HOLY_GRAIL+PULLBACK順張り押し目特化・SLTP20D・30bps）",
        "logic_version": "v3_exp_no_rev",
        "settlement_mode": "SLTP_20D",
        "cost_bps": 30.0,
        "config": {"allow_reversal": False, "priority_order": "GRAIL_FIRST"},
    },
    {
        "trial_id": "T002",
        "hypothesis": "HOLY_GRAIL単体特化（20日EMA押し目のみ・SLTP20D・30bps）",
        "logic_version": "v3_exp_grail_only",
        "settlement_mode": "SLTP_20D",
        "cost_bps": 30.0,
        "config": {"allow_reversal": False, "allow_pullback": False, "priority_order": "GRAIL_FIRST"},
    },
    {
        "trial_id": "T003",
        "hypothesis": "HOLY_GRAIL優先＋PULLBACK厳選（REVERSAL除外・PULLBACK出来高1.5x＆RSI<55・30bps）",
        "logic_version": "v3_exp_grail_pb_strict",
        "settlement_mode": "SLTP_20D",
        "cost_bps": 30.0,
        "config": {
            "allow_reversal": False,
            "priority_order": "GRAIL_FIRST",
            "pullback_vol_min": 1.5,
            "pullback_rsi_max": 55.0,
        },
    },
    {
        "trial_id": "T004",
        "hypothesis": "SLワイド化（全A群・ATR14×3.0＆下限7%〜上限12%・ノイズ刈り軽減・30bps）",
        "logic_version": "v3_exp_sl_wide",
        "settlement_mode": "SLTP_20D",
        "cost_bps": 30.0,
        "config": {"sl_atr_mult": 3.0, "sl_min_pct": 7.0, "sl_max_pct": 12.0},
    },
    {
        "trial_id": "T005",
        "hypothesis": "終値ベースSL（全A群・引けSL割れ確認→翌朝始値成行撤退・日中ヒゲ刈り回避・30bps）",
        "logic_version": "v3_exp_close_sl",
        "settlement_mode": "SLTP_CLOSE_20D",
        "cost_bps": 30.0,
        "config": {},
    },
    {
        "trial_id": "T006",
        "hypothesis": "地合いハード遮断（全A群・日経平均200日線上限定・Phase3案B検証・30bps）",
        "logic_version": "v3_exp_nk200_gate",
        "settlement_mode": "SLTP_20D",
        "cost_bps": 30.0,
        "config": {"require_nk_above_200": True},
    },
    {
        "trial_id": "T007",
        "hypothesis": "複合案A：REVERSAL除外＋SLワイド化（ATR×3.0・7〜12%・SLTP20D・30bps）",
        "logic_version": "v3_exp_norev_slwide",
        "settlement_mode": "SLTP_20D",
        "cost_bps": 30.0,
        "config": {
            "allow_reversal": False,
            "priority_order": "GRAIL_FIRST",
            "sl_atr_mult": 3.0,
            "sl_min_pct": 7.0,
            "sl_max_pct": 12.0,
        },
    },
    {
        "trial_id": "T008",
        "hypothesis": "複合案B：HOLY_GRAIL単体＋SLワイド化（ATR×3.0・7〜12%・SLTP20D・30bps）",
        "logic_version": "v3_exp_grail_slwide",
        "settlement_mode": "SLTP_20D",
        "cost_bps": 30.0,
        "config": {
            "allow_reversal": False,
            "allow_pullback": False,
            "priority_order": "GRAIL_FIRST",
            "sl_atr_mult": 3.0,
            "sl_min_pct": 7.0,
            "sl_max_pct": 12.0,
        },
    },
    {
        "trial_id": "T009",
        "hypothesis": "複合案C：REVERSAL除外＋終値ベースSL（引け確認→翌朝寄成・30bps）",
        "logic_version": "v3_exp_norev_closesl",
        "settlement_mode": "SLTP_CLOSE_20D",
        "cost_bps": 30.0,
        "config": {"allow_reversal": False, "priority_order": "GRAIL_FIRST"},
    },
    {
        "trial_id": "T010",
        "hypothesis": "複合案D：HOLY_GRAIL単体＋終値ベースSL（引け確認→翌朝寄成・30bps）",
        "logic_version": "v3_exp_grail_closesl",
        "settlement_mode": "SLTP_CLOSE_20D",
        "cost_bps": 30.0,
        "config": {"allow_reversal": False, "allow_pullback": False, "priority_order": "GRAIL_FIRST"},
    },
    {
        "trial_id": "T011",
        "hypothesis": "一推し1日1枠運用：HOLY_GRAIL優先ランキング＋REVERSAL除外（SLTP20D・30bps）",
        "logic_version": "v3_exp_top1_grail_first",
        "settlement_mode": "SLTP_20D",
        "cost_bps": 30.0,
        "config": {
            "allow_reversal": False,
            "priority_order": "GRAIL_FIRST",
            "rank_mode": "GRAIL_FIRST",
            "daily_top_k": 1,
        },
    },
    {
        "trial_id": "T012",
        "hypothesis": "一推し1日1枠対照：現行v2ランキング（REVERSAL優先・全A群・SLTP20D・30bps）",
        "logic_version": "v2_top1_rev_first",
        "settlement_mode": "SLTP_20D",
        "cost_bps": 30.0,
        "config": {
            "rank_mode": "REVERSAL_FIRST",
            "daily_top_k": 1,
        },
    },
    {
        "trial_id": "T013",
        "hypothesis": "要因分解：HOLY_GRAIL単体＋SLワイド(7〜12%)・TP上限なし（利益伸ばし20日・30bps）",
        "logic_version": "v3_exp_grail_slwide_notp",
        "settlement_mode": "SLTP_20D",
        "cost_bps": 30.0,
        "config": {
            "allow_reversal": False,
            "allow_pullback": False,
            "priority_order": "GRAIL_FIRST",
            "sl_atr_mult": 3.0,
            "sl_min_pct": 7.0,
            "sl_max_pct": 12.0,
            "disable_tp": True,
        },
    },
    {
        "trial_id": "T014",
        "hypothesis": "要因分解：HOLY_GRAIL単体＋現行SL(5〜10%)・TP上限なし（利益伸ばし20日・30bps）",
        "logic_version": "v3_exp_grail_notp",
        "settlement_mode": "SLTP_20D",
        "cost_bps": 30.0,
        "config": {
            "allow_reversal": False,
            "allow_pullback": False,
            "priority_order": "GRAIL_FIRST",
            "disable_tp": True,
        },
    },
    {
        "trial_id": "T015",
        "hypothesis": "HOLY_GRAIL単体＋20日固定保有（SL/TPなし対照・30bps）",
        "logic_version": "v3_exp_grail_hold20",
        "settlement_mode": "HOLD_20D",
        "cost_bps": 30.0,
        "config": {
            "allow_reversal": False,
            "allow_pullback": False,
            "priority_order": "GRAIL_FIRST",
        },
    },
]


def run_experiment_suite(prices_dir, nk_ctx, cost_override=None):
    """事前定義した仮説スイート（T001〜）を同一厳格条件で一括オフラインSkeptic検証する。"""
    preloaded = preload_universe_data(prices_dir, nk_ctx)
    cal_dates = nk_ctx["ind"]["dates"]
    hold_map = {"SLTP_20D": 20, "SLTP_CLOSE_20D": 20, "HOLD_5D": 5, "HOLD_10D": 10, "HOLD_20D": 20}
    results = []

    print("=" * 90)
    print("🧪 Stock-analysis-system オフラインSkeptic改善仮説スイート検証（T001〜）")
    print("=" * 90)

    for exp in EXPERIMENT_SUITE:
        tid = exp["trial_id"]
        mode = exp["settlement_mode"]
        cost_bps = float(cost_override) if cost_override is not None else float(exp["cost_bps"])
        cfg = exp["config"]
        trades, price_maps, diag = simulate_trades(
            prices_dir, nk_ctx, settlement_mode=mode, cost_bps=cost_bps, config=cfg, preloaded=preloaded
        )
        is_trades = [t for t in trades if t["bucket"] == "IS"]
        oos_trades = [t for t in trades if t["bucket"] == "OOS"]
        h_days = hold_map[mode]
        is_st = compute_stats(is_trades, price_maps, cal_dates, hold_days=h_days, cost_bps=cost_bps)
        oos_st = compute_stats(oos_trades, price_maps, cal_dates, hold_days=h_days, cost_bps=cost_bps)
        verdict, reason = judge_skeptic_gate(is_st, oos_st)

        exit_counts = defaultdict(int)
        for t in oos_trades:
            exit_counts[t["exit_reason"]] += 1

        print(f"\n[{tid}] {exp['hypothesis']}")
        print(f"  判定: {verdict} ({reason})")
        print(
            f"  IS  ({is_st['count']:4d}件 / {is_st['daily_events']:4d}日): "
            f"勝率 {is_st['win_rate']:5.1f}% | 平均 {is_st['avg_ret']:+.3f}% | PF {is_st['pf']:4.2f} | "
            f"日経比 {is_st['bench_excess']:+.3f}% | NW日次t={is_st['nw_daily_t_stat']:+.2f}"
        )
        print(
            f"  OOS ({oos_st['count']:4d}件 / {oos_st['daily_events']:4d}日): "
            f"勝率 {oos_st['win_rate']:5.1f}% | 平均 {oos_st['avg_ret']:+.3f}% (日次 {oos_st['daily_avg_ret']:+.3f}%) | "
            f"PF {oos_st['pf']:4.2f} | MTM最大DD {oos_st['max_dd_pct']:+.2f}% | 日経比 {oos_st['bench_excess']:+.3f}% | "
            f"t={oos_st['t_stat']:+.2f} (NW日次t={oos_st['nw_daily_t_stat']:+.2f} / 素日次t={oos_st['naive_daily_t_stat']:+.2f})"
        )
        print(f"  OOS決済内訳: {dict(exit_counts)} | 見送り(ギャップ)={diag['skipped_gap_invalid']} / 地合い除外={diag['skipped_regime']}")

        results.append({
            "trial_id": tid,
            "hypothesis": exp["hypothesis"],
            "logic_version": exp["logic_version"],
            "settlement_mode": mode,
            "cost_bps": cost_bps,
            "is": is_st,
            "oos": oos_st,
            "both_halves_positive": (is_st["avg_ret"] > 0.0 and oos_st["avg_ret"] > 0.0),
            "verdict": verdict,
            "reason": reason,
            "oos_exit_reasons": dict(exit_counts),
            "diagnostics": diag,
        })
    return results


def main():
    parser = argparse.ArgumentParser(description="Stock-analysis-system 独立Skeptic検証ツール")
    parser.add_argument("--cost-bps", type=float, default=30.0, help="往復取引コスト(bps, デフォルト30=0.30%%)")
    parser.add_argument("--verify-date", type=str, default="2026-12-28", help="本番v2履歴との一致検証日")
    parser.add_argument("--json-out", type=str, default="", help="詳細結果JSONの出力先（任意）")
    parser.add_argument("--run-experiments", action="store_true", help="改善仮説スイート（T001〜）を一括検証")
    args = parser.parse_args()

    nk_ctx = build_nikkei_context(DEFAULT_PRICES_DIR)
    is_start = nk_ctx["valid_dates"][0]
    split_date = nk_ctx["split_date"]
    oos_end = nk_ctx["valid_dates"][-1]
    split_idx = nk_ctx["valid_dates"].index(split_date)
    oos_start = nk_ctx["valid_dates"][split_idx + 1] if split_idx + 1 < len(nk_ctx["valid_dates"]) else split_date
    cal_dates = nk_ctx["ind"]["dates"]

    if args.run_experiments:
        exp_results = run_experiment_suite(DEFAULT_PRICES_DIR, nk_ctx, cost_override=args.cost_bps)
        if args.json_out:
            out_obj = {
                "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "is_period": f"{is_start}..{split_date}",
                "oos_period": f"{oos_start}..{oos_end}",
                "cost_bps": args.cost_bps,
                "experiments": exp_results,
            }
            with open(args.json_out, "w", encoding="utf-8") as f:
                json.dump(out_obj, f, ensure_ascii=False, indent=2)
            print(f"\n💾 実験結果JSON出力: {args.json_out}")
        return

    print("=" * 78)
    print("🔍 Stock-analysis-system 独立Skeptic検証レポート（現行v2 純テクニカルA群・監査修正版）")
    print("=" * 78)
    print(f"共通カレンダー分割 (70/30): IS = {is_start} 〜 {split_date} | OOS = {oos_start} 〜 {oos_end}")
    print(f"往復コスト設定: {args.cost_bps:.0f} bps ({args.cost_bps/100.0:.2f}%) | 最大DD前提: 同時保有5枠上限(各20%)・日次MTM評価")
    print("")

    live_chk = verify_against_live_history(DEFAULT_PRICES_DIR, DEFAULT_HISTORY_DIR, nk_ctx, args.verify_date)
    a_note = "（※A群0件日のためscan_b数値突合で担保）" if live_chk.get("a_zero_note") else ""
    print(f"🧪 本番一致検証 ({args.verify_date}): {'✅ 完全一致' if live_chk['ok'] else '❌ 不一致'} {a_note}")
    print(f"   A群={live_chk.get('live_a_codes')} / B群={live_chk.get('live_b_codes')} / 数値照合={live_chk.get('checked_metrics')}指標 / 不一致={len(live_chk.get('mismatches', []))}件")
    print("")

    summary_out = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "is_period": f"{is_start}..{split_date}",
        "oos_period": f"{oos_start}..{oos_end}",
        "cost_bps": args.cost_bps,
        "live_check": live_chk,
        "modes": {},
    }

    hold_map = {"SLTP_20D": 20, "HOLD_5D": 5, "HOLD_10D": 10, "HOLD_20D": 20}
    for mode in ("SLTP_20D", "HOLD_5D", "HOLD_10D", "HOLD_20D"):
        trades, price_maps, diag = simulate_trades(DEFAULT_PRICES_DIR, nk_ctx, settlement_mode=mode, cost_bps=args.cost_bps)
        is_trades = [t for t in trades if t["bucket"] == "IS"]
        oos_trades = [t for t in trades if t["bucket"] == "OOS"]
        h_days = hold_map[mode]
        is_st = compute_stats(is_trades, price_maps, cal_dates, hold_days=h_days, cost_bps=args.cost_bps)
        oos_st = compute_stats(oos_trades, price_maps, cal_dates, hold_days=h_days, cost_bps=args.cost_bps)
        verdict, reason = judge_skeptic_gate(is_st, oos_st)

        print(f"--- [{mode}] 判定: {verdict} ({reason}) ---")
        print(f"  IS  ({is_st['count']:4d}件 / {is_st['daily_events']:4d}日): "
              f"勝率 {is_st['win_rate']:5.1f}% | 平均 {is_st['avg_ret']:+.3f}% (日次平均 {is_st['daily_avg_ret']:+.3f}%) | "
              f"PF {is_st['pf']:4.2f} | 日経比 {is_st['bench_excess']:+.3f}% | t={is_st['t_stat']:+.2f} (NW日次t={is_st['nw_daily_t_stat']:+.2f})")
        print(f"  OOS ({oos_st['count']:4d}件 / {oos_st['daily_events']:4d}日): "
              f"勝率 {oos_st['win_rate']:5.1f}% | 平均 {oos_st['avg_ret']:+.3f}% (日次平均 {oos_st['daily_avg_ret']:+.3f}%) | "
              f"PF {oos_st['pf']:4.2f} | MTM最大DD {oos_st['max_dd_pct']:+.2f}% | 日経比 {oos_st['bench_excess']:+.3f}% | "
              f"t={oos_st['t_stat']:+.2f} (NW日次t={oos_st['nw_daily_t_stat']:+.2f} / 素日次t={oos_st['naive_daily_t_stat']:+.2f})")

        mode_obj = {"is": is_st, "oos": oos_st, "verdict": verdict, "reason": reason, "diagnostics": diag}

        if mode == "SLTP_20D":
            print(f"  [診断] 読込={diag['tickers_loaded']}銘柄, ゴースト行除外={diag['ghost_rows_removed']}行, "
                  f"生シグナル={diag['raw_signals']}, 重複除外={diag['skipped_cooldown']}, "
                  f"翌朝ギャップ見送り={diag['skipped_gap_invalid']}, 境界パージ={diag['purged_boundary']}, "
                  f"ギャップSL約定={diag['gap_down_sl_fills']}, ベンチ欠損={diag['bench_missing_count']}件, "
                  f"異常値={diag['bad_rows_total']}/30%超={diag['jump_rows_total']}")

            print("  [パターン別内訳 (SLTP_20D)]")
            by_pat = {}
            for pat in ("PULLBACK", "HOLY_GRAIL", "REVERSAL"):
                p_is = compute_stats([t for t in is_trades if t["pattern"] == pat], hold_days=h_days)
                p_oos = compute_stats([t for t in oos_trades if t["pattern"] == pat], hold_days=h_days)
                by_pat[pat] = {"is": p_is, "oos": p_oos}
                print(f"    - {pat:10s} | IS: {p_is['count']:4d}件 平均{p_is['avg_ret']:+.3f}% (PF {p_is['pf']:.2f}, 日経比 {p_is['bench_excess']:+.3f}%) "
                      f"| OOS: {p_oos['count']:4d}件 平均{p_oos['avg_ret']:+.3f}% (日次平均{p_oos['daily_avg_ret']:+.3f}%, PF {p_oos['pf']:.2f}, 日経比 {p_oos['bench_excess']:+.3f}%, NW日次t={p_oos['nw_daily_t_stat']:+.2f})")

            print("  [地合い別内訳 (SLTP_20D / 日経平均200日線)]")
            by_reg = {}
            for label, flag in (("200日線上(良好/調整)", True), ("200日線下(警戒)", False)):
                r_is = compute_stats([t for t in is_trades if t["nk_above_200"] is flag], hold_days=h_days)
                r_oos = compute_stats([t for t in oos_trades if t["nk_above_200"] is flag], hold_days=h_days)
                r_all = compute_stats([t for t in trades if t["nk_above_200"] is flag], hold_days=h_days)
                by_reg[label] = {"is": r_is, "oos": r_oos, "all": r_all}
                print(f"    - {label:16s} | 全期間: {r_all['count']:4d}件 勝率{r_all['win_rate']:5.1f}% 平均{r_all['avg_ret']:+.3f}% PF{r_all['pf']:.2f} 日経比{r_all['bench_excess']:+.3f}% "
                      f"| OOS: {r_oos['count']:3d}件 平均{r_oos['avg_ret']:+.3f}%")

            exit_counts = defaultdict(int)
            for t in oos_trades:
                exit_counts[t["exit_reason"]] += 1
            print(f"  [OOS決済内訳] {dict(exit_counts)}")
            mode_obj["by_pattern"] = by_pat
            mode_obj["by_regime"] = by_reg
            mode_obj["oos_exit_reasons"] = dict(exit_counts)

        summary_out["modes"][mode] = mode_obj
        print("")

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump(summary_out, f, ensure_ascii=False, indent=2)
        print(f"💾 JSON出力: {args.json_out}")


if __name__ == "__main__":
    main()
