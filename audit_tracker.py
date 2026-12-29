"""
過去推奨銘柄の「自動答え合わせ・成績通信簿」モジュール。

設計方針:
- 手動登録に依存せず、public/history/*.json に記録された過去の本命（scan_a）および
  一推し（scan_a[0]）の推奨価格と、data/prices/{code}.csv の実株価を自動突合する。
- 既存の終値基準指標（後方互換）を維持しつつ、実戦精度を高めるため以下を併記算出する:
  1. 翌営業日始値（Next Open）基準・往復コスト控除後（デフォルト30bps=0.30%）リターン
  2. 同期間の日経平均（N225.csv）比較による超過リターン（アルファ）
  3. ギャップダウン始値約定（min(Open, sl_price)）を加味した SL/TP 確定後リターン
- 株式分割・併合により履歴JSONの当時価格とCSV（分割調整済み）が乖離する場合は、
  履歴JSONを改変せずにCSVの分割調整済みスケールへ自動整合し、異常値混入を防ぐ。
- 新ロジック切替日（LOGIC_V2_START_DATE）以降の成績を分離集計し、改善・改悪を数値で判定可能にする。
"""
import csv
import glob
import json
import os
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_HISTORY_DIR = os.path.join(BASE_DIR, "public", "history")
DEFAULT_PRICES_DIR = os.path.join(BASE_DIR, "data", "prices")

# v2 厳格ロジック切替日（この日以降の実配信を「新ロジック期」として分離集計する）
LOGIC_V2_START_DATE = "2026-12-28"

# 実戦シミュレーションのデフォルト往復取引コスト（30bps = 0.30%、skeptic_validator.pyと統一）
DEFAULT_ROUNDTRIP_COST_BPS = 30.0


def _load_price_series(code, prices_dir=DEFAULT_PRICES_DIR, cache=None, trading_dates_set=None):
    """
    data/prices/{code}.csv から (date, open, high, low, close) の昇順リストを返す。
    東証休場日ゴースト行（営業日外かつ出来高0、または出来高0かつO==H==L==C）を安全除外する。
    """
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
                if c <= 0:
                    continue
                if v is not None:
                    if v < 0:
                        continue
                    is_flat_zero_vol = (v == 0.0 and o == h == l == c)
                    is_non_trading_zero_vol = (
                        trading_dates_set is not None and d not in trading_dates_set and v == 0.0
                    )
                    if is_flat_zero_vol or is_non_trading_zero_vol:
                        continue
                rows.append((d, o, h, l, c))
    except Exception:
        rows = []
    rows.sort(key=lambda x: x[0])
    # 同一日付の重複行があれば最新を優先
    dedup = {}
    for r in rows:
        dedup[r[0]] = r
    rows = [dedup[k] for k in sorted(dedup.keys())]
    if cache is not None:
        cache[cache_key] = rows
    return rows


def _load_nikkei_map(prices_dir=DEFAULT_PRICES_DIR, cache=None):
    """N225.csv から {date: (open, high, low, close)} と営業日集合を返す。"""
    nk_rows = _load_price_series("N225", prices_dir=prices_dir, cache=cache, trading_dates_set=None)
    if not nk_rows:
        return {}, None
    nk_map = {r[0]: (r[1], r[2], r[3], r[4]) for r in nk_rows}
    return nk_map, set(nk_map.keys())


def _calc_nikkei_return(nk_map, start_date, end_date, start_field="close", end_field="close"):
    """指定2営業日間の日経平均リターン(%)を返す。データ欠損や0以下なら None。"""
    if not nk_map or start_date not in nk_map or end_date not in nk_map:
        return None
    idx_map = {"open": 0, "high": 1, "low": 2, "close": 3}
    s_val = nk_map[start_date][idx_map[start_field]]
    e_val = nk_map[end_date][idx_map[end_field]]
    if s_val <= 0 or e_val <= 0:
        return None
    return (e_val - s_val) / s_val * 100.0


def _safe_float(val):
    """不正な文字列やNoneを安全にfloat変換する（変換不能時はNone）。"""
    if val is None or val == "":
        return None
    try:
        v = float(val)
        return v if v == v else None  # NaN除外
    except (TypeError, ValueError):
        return None


def _extract_scan_a(report_data):
    """履歴JSONから scan_a リストを安全に取り出す（新旧スキーマ両対応）。"""
    if not isinstance(report_data, dict):
        return []
    if isinstance(report_data.get("scan_data"), dict):
        return report_data["scan_data"].get("scan_a") or []
    return report_data.get("scan_a") or []


def _summarize_horizon(returns, excesses=None):
    """リターン(%)リストと日経超過リターン(%)リストから件数・勝率・平均・ワースト・平均超過を集計する。"""
    n = len(returns)
    if n == 0:
        return {
            "count": 0,
            "win_rate": None,
            "avg_return": None,
            "worst": None,
            "avg_excess": None,
        }
    wins = sum(1 for r in returns if r > 0)
    avg = sum(returns) / n
    ex_valid = [e for e in (excesses or []) if e is not None]
    avg_ex = round(sum(ex_valid) / len(ex_valid), 2) if ex_valid else None
    return {
        "count": n,
        "win_rate": round(wins / n * 100.0, 1),
        "avg_return": round(avg, 2),
        "worst": round(min(returns), 2),
        "avg_excess": avg_ex,
    }


def _summarize_sltp(records):
    """SL/TPルール適用（ギャップダウン始値約定・コスト控除後）の確定済み成績を集計する。"""
    closed = [r for r in records if r.get("sltp_ret") is not None]
    rets = [r["sltp_ret"] for r in closed]
    exs = [r.get("sltp_excess") for r in closed]
    base = _summarize_horizon(rets, exs)
    sl_hits = sum(1 for r in closed if r.get("sltp_reason") in ("SL", "SL_GAP"))
    sl_gap_hits = sum(1 for r in closed if r.get("sltp_reason") == "SL_GAP")
    tp_hits = sum(1 for r in closed if r.get("sltp_reason") == "TP")
    time_exits = sum(1 for r in closed if r.get("sltp_reason") == "TIME_20D")
    gap_skips = sum(1 for r in records if r.get("sltp_reason") == "GAP_SKIP")
    base.update({
        "sl_hits": sl_hits,
        "sl_gap_hits": sl_gap_hits,
        "tp_hits": tp_hits,
        "time_exits": time_exits,
        "gap_skips": gap_skips,
    })
    return base


def _build_bucket_summary(records):
    """レコード一覧から 終値基準・翌朝始値基準・SL/TP確定後 の通信簿サマリーを作成する。"""
    h5 = [r["ret_5"] for r in records if r["ret_5"] is not None]
    h5_ex = [r.get("excess_ret_5") for r in records if r["ret_5"] is not None]
    h10 = [r["ret_10"] for r in records if r["ret_10"] is not None]
    h10_ex = [r.get("excess_ret_10") for r in records if r["ret_10"] is not None]
    h20 = [r["ret_20"] for r in records if r["ret_20"] is not None]
    h20_ex = [r.get("excess_ret_20") for r in records if r["ret_20"] is not None]

    no5 = [r["next_open_ret_5"] for r in records if r.get("next_open_ret_5") is not None]
    no5_ex = [r.get("next_open_excess_5") for r in records if r.get("next_open_ret_5") is not None]
    no10 = [r["next_open_ret_10"] for r in records if r.get("next_open_ret_10") is not None]
    no10_ex = [r.get("next_open_excess_10") for r in records if r.get("next_open_ret_10") is not None]
    no20 = [r["next_open_ret_20"] for r in records if r.get("next_open_ret_20") is not None]
    no20_ex = [r.get("next_open_excess_20") for r in records if r.get("next_open_ret_20") is not None]

    return {
        "total_picks": len(records),
        "d5": _summarize_horizon(h5, h5_ex),
        "d10": _summarize_horizon(h10, h10_ex),
        "d20": _summarize_horizon(h20, h20_ex),
        "next_open_d5": _summarize_horizon(no5, no5_ex),
        "next_open_d10": _summarize_horizon(no10, no10_ex),
        "next_open_d20": _summarize_horizon(no20, no20_ex),
        "sltp": _summarize_sltp(records),
    }


def evaluate_past_recommendations(
    target_date,
    history_dir=DEFAULT_HISTORY_DIR,
    prices_dir=DEFAULT_PRICES_DIR,
    lookback_days=100,
    v2_start_date=LOGIC_V2_START_DATE,
    cost_bps=DEFAULT_ROUNDTRIP_COST_BPS,
):
    """
    target_date より前に配信された履歴JSONを走査し、過去推奨の答え合わせデータを返す。
    """
    if not target_date or not os.path.isdir(history_dir):
        return None

    cost_pct = float(cost_bps) / 100.0
    try:
        tgt_dt = datetime.strptime(target_date[:10], "%Y-%m-%d")
        cutoff_str = (tgt_dt - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    except Exception:
        cutoff_str = "2026-01-01"

    files = sorted(glob.glob(os.path.join(history_dir, "*.json")))
    price_cache = {}
    nk_map, trading_dates_set = _load_nikkei_map(prices_dir=prices_dir, cache=price_cache)
    all_records = []
    top_records = []

    for fpath in files:
        fname = os.path.basename(fpath)
        fname_date = fname.replace(".json", "")[:10]
        if len(fname_date) != 10:
            continue
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue

        # data_date（実データ基準日）が存在すれば優先し、旧履歴の日付ズレを防止
        raw_data_date = str(data.get("data_date", "")).strip()[:10] if isinstance(data, dict) else ""
        rec_date = raw_data_date if (len(raw_data_date) == 10 and raw_data_date[4] == "-" and raw_data_date[7] == "-") else fname_date
        if rec_date >= target_date:
            continue
        if rec_date < cutoff_str and rec_date < v2_start_date:
            continue

        scan_a = _extract_scan_a(data)
        if not scan_a:
            continue

        for rank, item in enumerate(scan_a):
            code = str(item.get("code", "")).replace(".T", "").strip()
            name = item.get("name", code)
            if not code:
                continue

            series = _load_price_series(
                code, prices_dir=prices_dir, cache=price_cache, trading_dates_set=trading_dates_set
            )
            if not series:
                continue

            # target_date までのデータに制限して未来リークを防ぐ
            valid = [row for row in series if row[0] <= target_date]
            pos = -1
            for idx, row in enumerate(valid):
                if row[0] == rec_date:
                    pos = idx
                    break
            if pos < 0:
                continue

            csv_rec_close = valid[pos][4]
            parsed_item_price = _safe_float(item.get("price"))
            raw_rec_price = parsed_item_price if (parsed_item_price is not None and parsed_item_price > 0) else csv_rec_close
            if raw_rec_price <= 0 or csv_rec_close <= 0:
                continue

            # 株式分割・併合整合ガード（明らかな分割・併合＝25%超乖離時のみCSV調整済みスケールへ整合）
            split_scale = 1.0
            if abs(raw_rec_price - csv_rec_close) / csv_rec_close > 0.25:
                split_scale = csv_rec_close / raw_rec_price
                rec_price = csv_rec_close
            else:
                rec_price = raw_rec_price

            cur_row = valid[-1]
            cur_date = cur_row[0]
            cur_price = cur_row[4]
            elapsed_bdays = (len(valid) - 1) - pos
            if elapsed_bdays <= 0:
                continue

            cur_ret = round((cur_price - rec_price) / rec_price * 100.0, 2)
            cur_diff_yen = int(round(cur_price - rec_price))

            # 1. 終値基準リターン（既存互換）＋ 同期間日経平均比
            def _close_horizon(step):
                if pos + step >= len(valid):
                    return None, None
                exit_d, _, _, _, exit_c = valid[pos + step]
                r_val = round((exit_c - rec_price) / rec_price * 100.0, 2)
                b_val = _calc_nikkei_return(nk_map, rec_date, exit_d, start_field="close", end_field="close")
                ex_val = round(r_val - b_val, 2) if b_val is not None else None
                return r_val, ex_val

            ret_1, _ = _close_horizon(1)
            ret_5, excess_ret_5 = _close_horizon(5)
            ret_10, excess_ret_10 = _close_horizon(10)
            ret_20, excess_ret_20 = _close_horizon(20)

            # 2. 翌営業日始値（Next Open）基準・往復コスト控除後リターン ＋ 同期間日経平均比
            next_open = valid[pos + 1][1] if (pos + 1 < len(valid) and valid[pos + 1][1] > 0) else None
            next_open_date = valid[pos + 1][0] if next_open is not None else None

            def _next_open_horizon(step):
                if next_open is None or next_open <= 0 or (pos + step) >= len(valid):
                    return None, None
                exit_d, _, _, _, exit_c = valid[pos + step]
                gross = (exit_c - next_open) / next_open * 100.0
                net = round(gross - cost_pct, 2)
                b_val = _calc_nikkei_return(
                    nk_map, next_open_date, exit_d, start_field="open", end_field="close"
                )
                ex_val = round(net - b_val, 2) if b_val is not None else None
                return net, ex_val

            next_open_ret_5, next_open_excess_5 = _next_open_horizon(5)
            next_open_ret_10, next_open_excess_10 = _next_open_horizon(10)
            next_open_ret_20, next_open_excess_20 = _next_open_horizon(20)

            rr = item.get("risk_reward") if isinstance(item.get("risk_reward"), dict) else {}
            raw_sl = _safe_float(rr.get("sl_price"))
            raw_tp = _safe_float(rr.get("tp_price"))
            sl_price = round(raw_sl * split_scale, 1) if (raw_sl is not None and raw_sl > 0) else None
            tp_price = round(raw_tp * split_scale, 1) if (raw_tp is not None and raw_tp > 0) else None

            # 3. 推奨翌日〜20営業日（または現在）までの SL/TP 到達判定＆ギャップダウン始値約定反映
            hit_status = None
            sltp_ret = None
            sltp_excess = None
            sltp_reason = None
            check_end = min(len(valid) - 1, pos + 20)

            has_sltp = (sl_price is not None and tp_price is not None and next_open is not None and next_open > 0)
            gap_skip = False
            if has_sltp and (next_open <= sl_price or next_open >= tp_price):
                gap_skip = True
                sltp_reason = "GAP_SKIP"

            sltp_exit_price = None
            sltp_exit_date = None
            for j in range(pos + 1, check_end + 1):
                d_j, o_j, h_p, l_p, _c_j = valid[j]
                # ギャップダウン貫通時は始値約定（min(Open, sl_price)）で保守計上
                if sl_price is not None and j > pos + 1 and o_j > 0 and o_j <= sl_price:
                    hit_status = "⚠️撤退割れ"
                    if has_sltp and not gap_skip:
                        sltp_exit_price = min(o_j, sl_price)
                        sltp_exit_date = d_j
                        sltp_reason = "SL_GAP"
                    break
                if sl_price is not None and l_p > 0 and l_p <= sl_price:
                    hit_status = "⚠️撤退割れ"
                    if has_sltp and not gap_skip:
                        sltp_exit_price = sl_price
                        sltp_exit_date = d_j
                        sltp_reason = "SL"
                    break
                if tp_price is not None and h_p > 0 and h_p >= tp_price:
                    hit_status = "🎯目標到達"
                    if has_sltp and not gap_skip:
                        sltp_exit_price = tp_price
                        sltp_exit_date = d_j
                        sltp_reason = "TP"
                    break

            if has_sltp and not gap_skip and sltp_reason is None and elapsed_bdays >= 20:
                sltp_exit_date = valid[pos + 20][0]
                sltp_exit_price = valid[pos + 20][4]
                sltp_reason = "TIME_20D"

            if sltp_exit_price is not None and next_open is not None and next_open > 0:
                sltp_gross = (sltp_exit_price - next_open) / next_open * 100.0
                sltp_ret = round(sltp_gross - cost_pct, 2)
                end_field = "open" if sltp_reason == "SL_GAP" else "close"
                b_sltp = _calc_nikkei_return(
                    nk_map, next_open_date, sltp_exit_date, start_field="open", end_field=end_field
                )
                sltp_excess = round(sltp_ret - b_sltp, 2) if b_sltp is not None else None

            if gap_skip:
                status_tag = "⏭️寄り前条件外"
            elif hit_status:
                status_tag = hit_status
            elif elapsed_bdays >= 20:
                status_tag = "✅1か月終了" if (ret_20 is not None and ret_20 > 0) else "📉1か月終了"
            elif cur_ret >= 3.0:
                status_tag = "📈順調"
            elif cur_ret <= -3.0:
                status_tag = "📉調整中"
            else:
                status_tag = "➖もみ合い"

            rec_obj = {
                "rec_date": rec_date,
                "code": code,
                "name": name,
                "rank": rank,
                "is_top_pick": (rank == 0),
                "is_v2": (rec_date >= v2_start_date),
                "rec_price": int(round(rec_price)),
                "cur_price": int(round(cur_price)),
                "cur_date": cur_date,
                "cur_ret": cur_ret,
                "cur_diff_yen": cur_diff_yen,
                "elapsed_bdays": elapsed_bdays,
                "ret_1": ret_1,
                "ret_5": ret_5,
                "ret_10": ret_10,
                "ret_20": ret_20,
                "excess_ret_5": excess_ret_5,
                "excess_ret_10": excess_ret_10,
                "excess_ret_20": excess_ret_20,
                "next_open_price": round(next_open, 1) if next_open is not None else None,
                "next_open_ret_5": next_open_ret_5,
                "next_open_ret_10": next_open_ret_10,
                "next_open_ret_20": next_open_ret_20,
                "next_open_excess_5": next_open_excess_5,
                "next_open_excess_10": next_open_excess_10,
                "next_open_excess_20": next_open_excess_20,
                "sl_price": sl_price,
                "tp_price": tp_price,
                "sltp_ret": sltp_ret,
                "sltp_excess": sltp_excess,
                "sltp_reason": sltp_reason,
                "split_adjusted": (split_scale != 1.0),
                "status_tag": status_tag,
                "ai_verdict": item.get("ai_verdict", ""),
            }
            all_records.append(rec_obj)
            if rank == 0:
                top_records.append(rec_obj)

    # 直近20営業日以内の「一推し」追跡リスト（新しい順・最大6件、同銘柄連発時は最新を優先しつつ履歴を残す）
    recent_active_top = [
        r for r in reversed(top_records)
        if r["elapsed_bdays"] <= 20
    ][:6]

    # 新ロジック期（v2_start_date以降）と直近全体（lookback期間）を分離集計
    v2_all = [r for r in all_records if r["is_v2"]]
    v2_top = [r for r in top_records if r["is_v2"]]
    recent_all = [r for r in all_records if r["rec_date"] >= cutoff_str]
    recent_top = [r for r in top_records if r["rec_date"] >= cutoff_str]

    return {
        "target_date": target_date,
        "v2_start_date": v2_start_date,
        "cost_bps": cost_bps,
        "recent_active_top": recent_active_top,
        "v2_top_summary": _build_bucket_summary(v2_top),
        "v2_all_summary": _build_bucket_summary(v2_all),
        "recent_top_summary": _build_bucket_summary(recent_top),
        "recent_all_summary": _build_bucket_summary(recent_all),
    }


def _fmt_excess_str(val):
    if val is None:
        return ""
    sign = "+" if val > 0 else ""
    return f" / 日経比 {sign}{val:.2f}%"


def _fmt_horizon_line(label, h, h_next_open=None):
    if not h or h["count"] == 0:
        return f"  {label}：データ蓄積待ち"
    sign = "+" if h["avg_return"] > 0 else ""
    ex_s = _fmt_excess_str(h.get("avg_excess"))
    base = f"  {label}：勝率 {h['win_rate']:.1f}% ／ 平均 {sign}{h['avg_return']:.2f}%{ex_s}（{h['count']}件）"
    if h_next_open and h_next_open.get("count", 0) > 0:
        no_sign = "+" if h_next_open["avg_return"] > 0 else ""
        no_ex = _fmt_excess_str(h_next_open.get("avg_excess"))
        base += (
            f"\n    └ 実戦(翌朝始値・コスト後)：勝率 {h_next_open['win_rate']:.1f}% ／ "
            f"平均 {no_sign}{h_next_open['avg_return']:.2f}%{no_ex}（{h_next_open['count']}件）"
        )
    return base


def _fmt_sltp_line(sltp):
    if not sltp or sltp.get("count", 0) == 0:
        return None
    sign = "+" if sltp["avg_return"] > 0 else ""
    ex_s = _fmt_excess_str(sltp.get("avg_excess"))
    skip_s = f", 見送り{sltp['gap_skips']}" if sltp.get("gap_skips", 0) > 0 else ""
    return (
        f"  SL/TP確定後(翌朝始値・コスト後)：勝率 {sltp['win_rate']:.1f}% ／ "
        f"平均 {sign}{sltp['avg_return']:.2f}%{ex_s}（{sltp['count']}件："
        f"TP {sltp['tp_hits']} / SL {sltp['sl_hits']} / 満期 {sltp['time_exits']}{skip_s}）"
    )


def format_audit_one_liner(audit_res):
    """メール冒頭3行サマリー用の1行通信簿を返す。"""
    if not audit_res:
        return "過去推奨通信簿：集計データなし"
    v2 = audit_res.get("v2_all_summary") or {}
    if v2.get("d5", {}).get("count", 0) > 0:
        d5 = v2["d5"]
        d20 = v2["d20"]
        no5 = v2.get("next_open_d5") or {}
        no5_s = f"/翌朝{no5['avg_return']:+.1f}%" if no5.get("count", 0) > 0 else ""
        s5 = f"1週後 {d5['win_rate']:.0f}%({d5['avg_return']:+.1f}%{no5_s})"
        s20 = f" / 1か月後 {d20['win_rate']:.0f}%({d20['avg_return']:+.1f}%)" if d20["count"] > 0 else ""
        return f"新ロジック通信簿：{s5}{s20}"
    rec = audit_res.get("recent_all_summary") or {}
    d5 = rec.get("d5") or {}
    d20 = rec.get("d20") or {}
    parts = []
    if d5.get("count", 0) > 0:
        ex5 = f" 日経比{d5['avg_excess']:+.1f}%" if d5.get("avg_excess") is not None else ""
        parts.append(f"1週後 勝率{d5['win_rate']:.0f}%({d5['avg_return']:+.1f}%{ex5})")
    if d20.get("count", 0) > 0:
        ex20 = f" 日経比{d20['avg_excess']:+.1f}%" if d20.get("avg_excess") is not None else ""
        parts.append(f"1か月後 勝率{d20['win_rate']:.0f}%({d20['avg_return']:+.1f}%{ex20})")
    if parts:
        return f"直近3か月参考実績（旧ロジック含）：{' ／ '.join(parts)}"
    return "新ロジック通信簿：検証カウント開始（蓄積待ち）"


def format_audit_email_section(audit_res):
    """メール本文用の「過去推奨の自動答え合わせ ＆ 成績通信簿」セクションを生成する。"""
    if not audit_res:
        return ""

    lines = []
    recent_top = audit_res.get("recent_active_top") or []
    v2_start = audit_res.get("v2_start_date", LOGIC_V2_START_DATE)
    v2_all = audit_res.get("v2_all_summary") or {}
    recent_all = audit_res.get("recent_all_summary") or {}
    cost_pct = float(audit_res.get("cost_bps", DEFAULT_ROUNDTRIP_COST_BPS)) / 100.0

    if recent_top:
        lines.append("【📝 過去「一推し」の自動答え合わせ（直近1か月以内）】")
        for r in recent_top:
            d_short = r["rec_date"][5:].replace("-", "/")
            sign = "+" if r["cur_ret"] > 0 else ""
            ver_tag = "[新]" if r["is_v2"] else "[旧]"
            lines.append(
                f"・{d_short}{ver_tag} {r['code']} {r['name']}：{r['rec_price']:,}円 → {r['cur_price']:,}円"
                f"（{sign}{r['cur_ret']:.1f}% / {r['elapsed_bdays']}営業日）[{r['status_tag']}]"
            )
        lines.append("")

    lines.append(f"【📊 本命推奨の自動通信簿（言いっぱなし防止検証・実戦コスト往復{cost_pct:.2f}%控除併記）】")
    if v2_all.get("total_picks", 0) > 0:
        lines.append(f"■ 新ロジック期（{v2_start}〜 / 累計 {v2_all['total_picks']}件）")
        lines.append(_fmt_horizon_line("1週間後(5営業日)", v2_all["d5"], v2_all.get("next_open_d5")))
        lines.append(_fmt_horizon_line("2週間後(10営業日)", v2_all["d10"], v2_all.get("next_open_d10")))
        lines.append(_fmt_horizon_line("1か月後(20営業日)", v2_all["d20"], v2_all.get("next_open_d20")))
        sltp_ln = _fmt_sltp_line(v2_all.get("sltp"))
        if sltp_ln:
            lines.append(sltp_ln)
    else:
        lines.append(f"■ 新ロジック期（{v2_start}〜）：これから推奨銘柄の1週・2週・1か月後を自動記録します")

    if recent_all.get("total_picks", 0) > 0:
        lines.append(f"■ 参考：直近3か月（旧ロジック期含む / {recent_all['total_picks']}件）")
        lines.append(_fmt_horizon_line("1週間後(5営業日)", recent_all["d5"], recent_all.get("next_open_d5")))
        lines.append(_fmt_horizon_line("2週間後(10営業日)", recent_all["d10"], recent_all.get("next_open_d10")))
        lines.append(_fmt_horizon_line("1か月後(20営業日)", recent_all["d20"], recent_all.get("next_open_d20")))
        sltp_ln = _fmt_sltp_line(recent_all.get("sltp"))
        if sltp_ln:
            lines.append(sltp_ln)
    lines.append("")
    return "\n".join(lines)


def format_audit_html_section(audit_res):
    """Webダッシュボード用の「過去推奨の自動答え合わせ ＆ 成績通信簿」HTMLを生成する。"""
    if not audit_res:
        return ""

    recent_top = audit_res.get("recent_active_top") or []
    v2_all = audit_res.get("v2_all_summary") or {}
    recent_all = audit_res.get("recent_all_summary") or {}
    v2_start = audit_res.get("v2_start_date", LOGIC_V2_START_DATE)
    cost_pct = float(audit_res.get("cost_bps", DEFAULT_ROUNDTRIP_COST_BPS)) / 100.0

    rows_html = ""
    for r in recent_top:
        d_short = r["rec_date"][5:].replace("-", "/")
        color = "#69f0ae" if r["cur_ret"] > 0 else ("#ff5252" if r["cur_ret"] < 0 else "#9e9e9e")
        sign = "+" if r["cur_ret"] > 0 else ""
        ver_badge = '<span style="background:#1b5e20;color:#c8e6c9;padding:1px 5px;border-radius:3px;font-size:0.72rem;margin-right:4px;">新</span>' if r["is_v2"] else '<span style="background:#424242;color:#ccc;padding:1px 5px;border-radius:3px;font-size:0.72rem;margin-right:4px;">旧</span>'
        rows_html += f"""
        <div class="card" style="border-left: 4px solid {color}; margin-bottom: 8px; padding: 10px 14px;">
            <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:6px;">
                <div>
                    {ver_badge}<strong style="color:#fff;">{r['code']} {r['name']}</strong>
                    <span style="color:#aaa; font-size:0.82rem; margin-left:6px;">{d_short}推奨 {r['rec_price']:,}円 ({r['elapsed_bdays']}営業日経過)</span>
                </div>
                <div style="text-align:right;">
                    <strong style="color:#fff;">{r['cur_price']:,}円</strong>
                    <span style="color:{color}; font-weight:bold; margin-left:6px;">{sign}{r['cur_ret']:.1f}%</span>
                    <span style="color:#ffd54f; font-size:0.8rem; margin-left:6px;">[{r['status_tag']}]</span>
                </div>
            </div>
        </div>
        """

    def _stat_cell(h):
        if not h or h.get("count", 0) == 0:
            return "<td style='padding:6px 4px;text-align:right;color:#777;'>-</td>"
        col = "#69f0ae" if h["avg_return"] > 0 else "#ff8a80"
        ex = h.get("avg_excess")
        ex_html = ""
        if ex is not None:
            ex_col = "#80cbc4" if ex >= 0 else "#ffab91"
            ex_html = f"<br><span style='color:{ex_col};font-size:0.72rem;'>日経比 {ex:+.1f}%</span>"
        return (
            f"<td style='padding:6px 4px;text-align:right;color:{col};'>"
            f"{h['win_rate']:.0f}% / {h['avg_return']:+.1f}%{ex_html}"
            f"<br><span style='color:#888;font-size:0.72rem;'>({h['count']}件)</span></td>"
        )

    def _stat_rows(title, summary_dict):
        if not summary_dict or summary_dict.get("total_picks", 0) == 0:
            return f"<tr><td style='padding:6px 4px;'>{title}</td><td colspan='3' style='padding:6px 4px;color:#888;'>データ蓄積待ち</td></tr>"
        close_cells = "".join(_stat_cell(summary_dict.get(k)) for k in ("d5", "d10", "d20"))
        no_cells = "".join(_stat_cell(summary_dict.get(k)) for k in ("next_open_d5", "next_open_d10", "next_open_d20"))
        sltp = summary_dict.get("sltp") or {}
        sltp_row = ""
        if sltp.get("count", 0) > 0:
            scol = "#69f0ae" if sltp["avg_return"] > 0 else "#ff8a80"
            sex = f" ／ 日経比 {sltp['avg_excess']:+.2f}%" if sltp.get("avg_excess") is not None else ""
            skip_html = f"/見送り{sltp['gap_skips']}" if sltp.get("gap_skips", 0) > 0 else ""
            sltp_row = (
                f"<tr style='border-bottom:1px solid rgba(255,255,255,0.10);background:rgba(255,255,255,0.02);'>"
                f"<td style='padding:5px 4px;color:#b0bec5;font-size:0.78rem;'>└ SL/TP確定後</td>"
                f"<td colspan='3' style='padding:5px 4px;text-align:right;color:{scol};font-size:0.8rem;'>"
                f"勝率 {sltp['win_rate']:.1f}% ／ 平均 {sltp['avg_return']:+.2f}%{sex} "
                f"<span style='color:#888;'>({sltp['count']}件: TP{sltp['tp_hits']}/SL{sltp['sl_hits']}/満期{sltp['time_exits']}{skip_html})</span>"
                f"</td></tr>"
            )
        return (
            f"<tr style='border-bottom:1px solid rgba(255,255,255,0.05);'>"
            f"<td style='padding:6px 4px;font-weight:bold;'>{title}<br><span style='color:#888;font-size:0.7rem;'>終値基準</span></td>"
            f"{close_cells}</tr>"
            f"<tr style='border-bottom:1px solid rgba(255,255,255,0.05);'>"
            f"<td style='padding:6px 4px;color:#90caf9;font-size:0.78rem;'>└ 実戦(翌朝始値)<br><span style='color:#777;font-size:0.68rem;'>往復{cost_pct:.2f}%控除</span></td>"
            f"{no_cells}</tr>"
            f"{sltp_row}"
        )

    table_html = f"""
    <div class="card" style="border-left: 4px solid #7c4dff; margin-bottom: 14px;">
        <div style="font-weight:bold; color:#b388ff; margin-bottom:8px;">📊 推奨銘柄の自動通信簿（終値基準 ＋ 実戦・翌朝始値＆日経平均比）</div>
        <table style="width:100%; border-collapse:collapse; font-size:0.85rem; color:#e0e0e0;">
            <tr style="border-bottom:1px solid rgba(255,255,255,0.12); color:#9fa8da;">
                <th style="padding:6px 4px; text-align:left;">区分</th>
                <th style="padding:6px 4px; text-align:right;">1週間後(5日)</th>
                <th style="padding:6px 4px; text-align:right;">2週間後(10日)</th>
                <th style="padding:6px 4px; text-align:right;">1か月後(20日)</th>
            </tr>
            {_stat_rows(f"新ロジック({v2_start}〜)", v2_all)}
            {_stat_rows("直近3か月参考(旧含)", recent_all)}
        </table>
    </div>
    """

    if not rows_html and not recent_all.get("total_picks"):
        return ""

    return (
        '<h2 style="color: #b388ff; border-left: 4px solid #b388ff; margin-top: 25px; margin-bottom: 10px;">'
        '📝 過去推奨の自動答え合わせ ＆ 成績通信簿</h2>'
        + table_html
        + rows_html
    )
