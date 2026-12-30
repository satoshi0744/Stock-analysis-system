"""
王道サイン達成銘柄（GC/DC・W底初突破・W天井初割れ）の「月次1か月後フィードバック」モジュール。

設計方針:
- public/history/*.json に日々記録された `classic_signals` の実配信履歴のみを一次データとして参照する
  （バックテストと実配信結果を混同しない＝誠実性原則）。
- シグナル発生日から20営業日（約1か月）経過した銘柄について、以下を自動答え合わせする:
  1. 終値基準の1か月後リターン（%）および同期間の日経平均比（超過リターン）
  2. 実戦ベース（翌営業日始値エントリー・往復0.30%コスト控除後）の1か月後リターン（%）
  3. 強気サイン（GC / W底突破）と警戒サイン（DC / W天井割れ）の別集計
- 株式分割・併合による25%超乖離は履歴JSONを改変せずにCSV調整スケールへ整合する。
- 毎月最初の営業日（前回処理済みデータ日と今回の `target_date` の月 `YYYY-MM` が切り替わった日）を
  「月次フィードバック配信日（is_monthly_report_day=True）」として判定し、メール＆ダッシュボード上部へ展開する。
"""
import csv
import glob
import json
import math
import os
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_HISTORY_DIR = os.path.join(BASE_DIR, "public", "history")
DEFAULT_PRICES_DIR = os.path.join(BASE_DIR, "data", "prices")
DEFAULT_ROUNDTRIP_COST_BPS = 30.0
HORIZON_BDAYS = 20  # 約1か月（20営業日）


def _load_price_series(code, prices_dir=DEFAULT_PRICES_DIR, cache=None, trading_dates_set=None):
    clean = str(code).replace("^", "").replace(".T", "").strip()
    cache_key = (clean, trading_dates_set is not None)
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    csv_path = os.path.join(prices_dir, f"{clean}.csv")
    if not os.path.exists(csv_path):
        if cache is not None:
            cache[cache_key] = None
        return None
    rows = []
    try:
        with open(csv_path, "r", encoding="utf-8-sig") as f:
            reader = csv.reader(f)
            next(reader, None)
            for parts in reader:
                if len(parts) < 5:
                    continue
                d = parts[0][:10]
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
        rows = []
    dedup = {r[0]: r for r in rows}
    rows = [dedup[k] for k in sorted(dedup.keys())]
    if cache is not None:
        cache[cache_key] = rows
    return rows


def _safe_float(val):
    if val is None or val == "":
        return None
    try:
        v = float(val)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _summarize_group(records, expect_down=False):
    """
    20営業日経過済みレコード群を集計する。
    expect_down=True（警戒サイン：DC / W天井割れ）の場合は「下落回避的中率（ret < 0 の割合）」を的中率とする。
    """
    matured = [r for r in records if r.get("ret_20") is not None]
    n = len(matured)
    if n == 0:
        return {
            "total_recorded": len(records),
            "matured_count": 0,
            "hit_rate": None,
            "avg_ret_20": None,
            "avg_excess_20": None,
            "avg_next_open_20": None,
            "best": None,
            "worst": None,
        }

    rets = [r["ret_20"] for r in matured]
    hits = sum(1 for x in rets if (x < 0 if expect_down else x > 0))
    ex_list = [r["excess_20"] for r in matured if r.get("excess_20") is not None]
    no_list = [r["next_open_ret_20"] for r in matured if r.get("next_open_ret_20") is not None]

    if expect_down:
        # 警戒サイン（下落予測）は下落幅が大きいほど「的中（best）」、逆行上昇が「外れ（worst）」
        best_rec = min(matured, key=lambda x: x["ret_20"])
        worst_rec = max(matured, key=lambda x: x["ret_20"])
    else:
        best_rec = max(matured, key=lambda x: x["ret_20"])
        worst_rec = min(matured, key=lambda x: x["ret_20"])

    return {
        "total_recorded": len(records),
        "matured_count": n,
        "hit_rate": round(hits / n * 100.0, 1),
        "avg_ret_20": round(sum(rets) / n, 2),
        "avg_excess_20": round(sum(ex_list) / len(ex_list), 2) if ex_list else None,
        "avg_next_open_20": round(sum(no_list) / len(no_list), 2) if no_list else None,
        "best": {
            "code": best_rec["code"],
            "name": best_rec["name"],
            "sig_date": best_rec["sig_date"],
            "ret_20": best_rec["ret_20"],
            "labels": best_rec["labels"],
        },
        "worst": {
            "code": worst_rec["code"],
            "name": worst_rec["name"],
            "sig_date": worst_rec["sig_date"],
            "ret_20": worst_rec["ret_20"],
            "labels": worst_rec["labels"],
        },
    }


def is_first_trading_day_of_month(target_date, prev_processed_date=None):
    """前回処理日と今回対象日の月(YYYY-MM)が切り替わった場合、月次フィードバック配信日と判定する。"""
    if not target_date or len(str(target_date)) < 7:
        return False
    if not prev_processed_date or len(str(prev_processed_date)) < 7:
        return False
    return str(target_date)[:7] != str(prev_processed_date)[:7]


def evaluate_monthly_signal_feedback(
    target_date,
    prev_processed_date=None,
    history_dir=DEFAULT_HISTORY_DIR,
    prices_dir=DEFAULT_PRICES_DIR,
    lookback_days=75,
    cost_bps=DEFAULT_ROUNDTRIP_COST_BPS,
    force_monthly_banner=False,
):
    """
    過去履歴JSONの `classic_signals` を走査し、1か月後（20営業日後）の動きを集計する。
    """
    is_monthly_day = bool(force_monthly_banner) or is_first_trading_day_of_month(target_date, prev_processed_date)
    if not target_date or not os.path.isdir(history_dir):
        return {
            "target_date": target_date or "",
            "is_monthly_report_day": is_monthly_day,
            "lookback_days": lookback_days,
            "cost_bps": cost_bps,
            "bullish_summary": _summarize_group([], expect_down=False),
            "bearish_summary": _summarize_group([], expect_down=True),
            "recent_matured": [],
        }

    cost_pct = float(cost_bps) / 100.0
    try:
        tgt_dt = datetime.strptime(target_date[:10], "%Y-%m-%d")
        cutoff_str = (tgt_dt - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    except Exception:
        cutoff_str = "2026-01-01"

    price_cache = {}
    nk_rows = _load_price_series("N225", prices_dir=prices_dir, cache=price_cache, trading_dates_set=None) or []
    nk_map = {r[0]: (r[1], r[4]) for r in nk_rows}
    tset = set(nk_map.keys()) if nk_map else None

    files = sorted(glob.glob(os.path.join(history_dir, "*.json")))
    bullish_recs = []
    bearish_recs = []
    seen_keys = set()

    for fpath in files:
        fname_date = os.path.basename(fpath).replace(".json", "")[:10]
        if len(fname_date) != 10:
            continue
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        cs = data.get("classic_signals")
        if not isinstance(cs, dict):
            continue

        raw_dd = str(data.get("data_date", "")).strip()[:10]
        sig_date = raw_dd if (len(raw_dd) == 10 and raw_dd[4] == "-" and raw_dd[7] == "-") else fname_date
        if sig_date >= target_date or sig_date < cutoff_str:
            continue

        for direction, bucket in (("bullish", bullish_recs), ("bearish", bearish_recs)):
            for item in (cs.get(direction) or []):
                code = str(item.get("code", "")).replace(".T", "").strip()
                name = item.get("name", code)
                if not code:
                    continue
                dedup_key = (sig_date, code, direction)
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)
                series = _load_price_series(code, prices_dir=prices_dir, cache=price_cache, trading_dates_set=tset)
                if not series:
                    continue
                # 未来リーク防止
                valid = [r for r in series if r[0] <= target_date]
                pos = next((i for i, r in enumerate(valid) if r[0] == sig_date), -1)
                if pos < 0:
                    continue
                csv_close = valid[pos][4]
                raw_p = _safe_float(item.get("price"))
                sig_price = raw_p if (raw_p is not None and raw_p > 0) else csv_close
                if sig_price <= 0 or csv_close <= 0:
                    continue
                # 株式分割整合ガード（25%超乖離時はCSV調整済みスケールへ整合）
                if abs(sig_price - csv_close) / csv_close > 0.25:
                    sig_price = csv_close

                ret_20 = None
                excess_20 = None
                next_open_ret_20 = None
                exit_date = None
                exit_price = None

                if pos + HORIZON_BDAYS < len(valid):
                    exit_date = valid[pos + HORIZON_BDAYS][0]
                    exit_price = valid[pos + HORIZON_BDAYS][4]
                    ret_20 = round((exit_price - sig_price) / sig_price * 100.0, 2)
                    if sig_date in nk_map and exit_date in nk_map and nk_map[sig_date][1] > 0:
                        nk_r = (nk_map[exit_date][1] - nk_map[sig_date][1]) / nk_map[sig_date][1] * 100.0
                        excess_20 = round(ret_20 - nk_r, 2)
                    next_o = valid[pos + 1][1] if (pos + 1 < len(valid) and valid[pos + 1][1] > 0) else None
                    if next_o is not None and next_o > 0:
                        next_open_ret_20 = round(((exit_price - next_o) / next_o * 100.0) - cost_pct, 2)

                bucket.append({
                    "sig_date": sig_date,
                    "exit_date": exit_date,
                    "code": code,
                    "name": name,
                    "direction": direction,
                    "labels": item.get("labels") or [],
                    "sig_price": int(round(sig_price)),
                    "exit_price": int(round(exit_price)) if exit_price is not None else None,
                    "ret_20": ret_20,
                    "excess_20": excess_20,
                    "next_open_ret_20": next_open_ret_20,
                })

    all_matured = [r for r in (bullish_recs + bearish_recs) if r.get("ret_20") is not None]
    all_matured.sort(key=lambda x: (x["sig_date"], x["code"]), reverse=True)

    return {
        "target_date": target_date,
        "is_monthly_report_day": is_monthly_day,
        "lookback_days": lookback_days,
        "cost_bps": cost_bps,
        "bullish_summary": _summarize_group(bullish_recs, expect_down=False),
        "bearish_summary": _summarize_group(bearish_recs, expect_down=True),
        "recent_matured": all_matured[:10],
    }


def format_monthly_feedback_email(fb):
    """月次フィードバック用のメール本文セクションを生成する。"""
    if not fb:
        return ""
    bs = fb.get("bullish_summary") or {}
    ss = fb.get("bearish_summary") or {}
    total_rec = bs.get("total_recorded", 0) + ss.get("total_recorded", 0)
    total_mat = bs.get("matured_count", 0) + ss.get("matured_count", 0)
    lb_days = fb.get("lookback_days", 75)
    cost_pct = float(fb.get("cost_bps", DEFAULT_ROUNDTRIP_COST_BPS)) / 100.0

    lines = [f"【📅 月次フィードバック：直近{lb_days}日間の王道サイン1か月後（20営業日後）答え合わせ】"]
    if total_mat == 0:
        lines.append(
            f"・現在、直近{lb_days}日間の実配信サインを {total_rec}件 記録中（20営業日経過した分から来月以降に自動で1か月後リターンを集計します）。"
        )
        lines.append("")
        return "\n".join(lines)

    if bs.get("matured_count", 0) > 0:
        b_hit = _safe_float(bs.get("hit_rate"))
        b_ret = _safe_float(bs.get("avg_ret_20"))
        b_ex = _safe_float(bs.get("avg_excess_20"))
        b_no = _safe_float(bs.get("avg_next_open_20"))
        ex_s = f" / 日経比 {b_ex:+.2f}%" if b_ex is not None else ""
        no_s = f"（翌朝始値・往復{cost_pct:.2f}%コスト後 {b_no:+.2f}%）" if b_no is not None else ""
        hit_s = f"{b_hit:.1f}%" if b_hit is not None else "---"
        ret_s = f"{b_ret:+.2f}%" if b_ret is not None else "---"
        lines.append(
            f"■ 強気サイン（GC / W底突破：{bs['matured_count']}件）"
            f"：上昇率 {hit_s} ／ 平均 {ret_s}{ex_s}{no_s}"
        )
        if bs.get("best") and _safe_float(bs["best"].get("ret_20")) is not None:
            b = bs["best"]
            lines.append(f"  ・好調例：{str(b.get('sig_date', ''))[5:]} {b.get('code', '')} {b.get('name', '')}（{float(b['ret_20']):+.1f}%）")
        if bs.get("worst") and _safe_float(bs["worst"].get("ret_20")) is not None:
            w = bs["worst"]
            lines.append(f"  ・逆行例：{str(w.get('sig_date', ''))[5:]} {w.get('code', '')} {w.get('name', '')}（{float(w['ret_20']):+.1f}%）")

    if ss.get("matured_count", 0) > 0:
        s_hit = _safe_float(ss.get("hit_rate"))
        s_ret = _safe_float(ss.get("avg_ret_20"))
        s_ex = _safe_float(ss.get("avg_excess_20"))
        ex_s = f" / 日経比 {s_ex:+.2f}%" if s_ex is not None else ""
        hit_s = f"{s_hit:.1f}%" if s_hit is not None else "---"
        ret_s = f"{s_ret:+.2f}%" if s_ret is not None else "---"
        lines.append(
            f"■ 警戒サイン（DC / W天井割れ：{ss['matured_count']}件）"
            f"：下落警戒的中率 {hit_s} ／ 平均 {ret_s}{ex_s}"
        )
    lines.append("")
    return "\n".join(lines)
