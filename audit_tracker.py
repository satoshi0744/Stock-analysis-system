"""
過去推奨銘柄の「自動答え合わせ・成績通信簿」モジュール。

設計方針:
- 手動登録に依存せず、public/history/*.json に記録された過去の本命（scan_a）および
  一推し（scan_a[0]）の推奨価格と、data/prices/{code}.csv の実株価を自動突合する。
- 翌日（1営業日後）だけでなく、5営業日後（1週）・10営業日後（2週）・20営業日後（1か月）
  の勝率・平均リターン・目標到達／撤退割れ状況を客観的に可視化し「言いっぱなし」を防ぐ。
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


def _load_price_series(code, prices_dir=DEFAULT_PRICES_DIR, cache=None):
    """data/prices/{code}.csv から (date, open, high, low, close) の昇順リストを返す。"""
    clean = str(code).replace("^", "").replace(".T", "").strip()
    if cache is not None and clean in cache:
        return cache[clean]
    csv_path = os.path.join(prices_dir, f"{clean}.csv")
    if not os.path.exists(csv_path):
        if cache is not None:
            cache[clean] = None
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
                except ValueError:
                    continue
                if c > 0:
                    rows.append((d, o, h, l, c))
    except Exception:
        rows = []
    rows.sort(key=lambda x: x[0])
    if cache is not None:
        cache[clean] = rows
    return rows


def _extract_scan_a(report_data):
    """履歴JSONから scan_a リストを安全に取り出す（新旧スキーマ両対応）。"""
    if not isinstance(report_data, dict):
        return []
    if isinstance(report_data.get("scan_data"), dict):
        return report_data["scan_data"].get("scan_a") or []
    return report_data.get("scan_a") or []


def _summarize_horizon(returns):
    """リターン(%)リストから件数・勝率・平均・ワーストを集計する。"""
    n = len(returns)
    if n == 0:
        return {"count": 0, "win_rate": None, "avg_return": None, "worst": None}
    wins = sum(1 for r in returns if r > 0)
    avg = sum(returns) / n
    return {
        "count": n,
        "win_rate": round(wins / n * 100.0, 1),
        "avg_return": round(avg, 2),
        "worst": round(min(returns), 2),
    }


def _build_bucket_summary(records):
    """レコード一覧から 5日/10日/20日/SLTP の通信簿サマリーを作成する。"""
    h5 = [r["ret_5"] for r in records if r["ret_5"] is not None]
    h10 = [r["ret_10"] for r in records if r["ret_10"] is not None]
    h20 = [r["ret_20"] for r in records if r["ret_20"] is not None]
    return {
        "total_picks": len(records),
        "d5": _summarize_horizon(h5),
        "d10": _summarize_horizon(h10),
        "d20": _summarize_horizon(h20),
    }


def evaluate_past_recommendations(
    target_date,
    history_dir=DEFAULT_HISTORY_DIR,
    prices_dir=DEFAULT_PRICES_DIR,
    lookback_days=100,
    v2_start_date=LOGIC_V2_START_DATE,
):
    """
    target_date より前に配信された履歴JSONを走査し、過去推奨の答え合わせデータを返す。
    """
    if not target_date or not os.path.isdir(history_dir):
        return None

    try:
        tgt_dt = datetime.strptime(target_date[:10], "%Y-%m-%d")
        cutoff_str = (tgt_dt - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    except Exception:
        cutoff_str = "2026-01-01"

    files = sorted(glob.glob(os.path.join(history_dir, "*.json")))
    price_cache = {}
    all_records = []
    top_records = []

    for fpath in files:
        fname = os.path.basename(fpath)
        rec_date = fname.replace(".json", "")[:10]
        if len(rec_date) != 10 or rec_date >= target_date:
            continue
        if rec_date < cutoff_str and rec_date < v2_start_date:
            continue
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue

        scan_a = _extract_scan_a(data)
        if not scan_a:
            continue

        for rank, item in enumerate(scan_a):
            code = str(item.get("code", "")).replace(".T", "").strip()
            name = item.get("name", code)
            if not code:
                continue

            series = _load_price_series(code, prices_dir=prices_dir, cache=price_cache)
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

            rec_price = float(item.get("price") or valid[pos][4])
            if rec_price <= 0:
                continue

            cur_row = valid[-1]
            cur_date = cur_row[0]
            cur_price = cur_row[4]
            elapsed_bdays = (len(valid) - 1) - pos
            if elapsed_bdays <= 0:
                continue

            cur_ret = round((cur_price - rec_price) / rec_price * 100.0, 2)
            cur_diff_yen = int(round(cur_price - rec_price))

            ret_1 = round((valid[pos + 1][4] - rec_price) / rec_price * 100.0, 2) if pos + 1 < len(valid) else None
            ret_5 = round((valid[pos + 5][4] - rec_price) / rec_price * 100.0, 2) if pos + 5 < len(valid) else None
            ret_10 = round((valid[pos + 10][4] - rec_price) / rec_price * 100.0, 2) if pos + 10 < len(valid) else None
            ret_20 = round((valid[pos + 20][4] - rec_price) / rec_price * 100.0, 2) if pos + 20 < len(valid) else None

            rr = item.get("risk_reward") if isinstance(item.get("risk_reward"), dict) else {}
            sl_price = rr.get("sl_price")
            tp_price = rr.get("tp_price")

            # 推奨翌日〜20営業日（または現在）までのSL/TP到達判定
            hit_status = None
            check_end = min(len(valid) - 1, pos + 20)
            for j in range(pos + 1, check_end + 1):
                _, _o, h_p, l_p, _c = valid[j]
                if sl_price and l_p <= float(sl_price):
                    hit_status = "⚠️撤退割れ"
                    break
                if tp_price and h_p >= float(tp_price):
                    hit_status = "🎯目標到達"
                    break

            if hit_status:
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
                "sl_price": sl_price,
                "tp_price": tp_price,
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
        "recent_active_top": recent_active_top,
        "v2_top_summary": _build_bucket_summary(v2_top),
        "v2_all_summary": _build_bucket_summary(v2_all),
        "recent_top_summary": _build_bucket_summary(recent_top),
        "recent_all_summary": _build_bucket_summary(recent_all),
    }


def _fmt_horizon_line(label, h):
    if not h or h["count"] == 0:
        return f"  {label}：データ蓄積待ち"
    sign = "+" if h["avg_return"] > 0 else ""
    return f"  {label}：勝率 {h['win_rate']:.1f}% ／ 平均 {sign}{h['avg_return']:.2f}%（{h['count']}件）"


def format_audit_one_liner(audit_res):
    """メール冒頭3行サマリー用の1行通信簿を返す。"""
    if not audit_res:
        return "過去推奨通信簿：集計データなし"
    v2 = audit_res.get("v2_all_summary") or {}
    if v2.get("d5", {}).get("count", 0) > 0:
        d5 = v2["d5"]
        d20 = v2["d20"]
        s5 = f"1週後 {d5['win_rate']:.0f}%({d5['avg_return']:+.1f}%)"
        s20 = f" / 1か月後 {d20['win_rate']:.0f}%({d20['avg_return']:+.1f}%)" if d20["count"] > 0 else ""
        return f"新ロジック通信簿：{s5}{s20}"
    rec = audit_res.get("recent_all_summary") or {}
    d5 = rec.get("d5") or {}
    d20 = rec.get("d20") or {}
    parts = []
    if d5.get("count", 0) > 0:
        parts.append(f"1週後 勝率{d5['win_rate']:.0f}%({d5['avg_return']:+.1f}%)")
    if d20.get("count", 0) > 0:
        parts.append(f"1か月後 勝率{d20['win_rate']:.0f}%({d20['avg_return']:+.1f}%)")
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

    lines.append("【📊 本命推奨の自動通信簿（言いっぱなし防止検証）】")
    if v2_all.get("total_picks", 0) > 0:
        lines.append(f"■ 新ロジック期（{v2_start}〜 / 累計 {v2_all['total_picks']}件）")
        lines.append(_fmt_horizon_line("1週間後(5営業日)", v2_all["d5"]))
        lines.append(_fmt_horizon_line("2週間後(10営業日)", v2_all["d10"]))
        lines.append(_fmt_horizon_line("1か月後(20営業日)", v2_all["d20"]))
    else:
        lines.append(f"■ 新ロジック期（{v2_start}〜）：これから推奨銘柄の1週・2週・1か月後を自動記録します")

    if recent_all.get("total_picks", 0) > 0:
        lines.append(f"■ 参考：直近3か月（旧ロジック期含む / {recent_all['total_picks']}件）")
        lines.append(_fmt_horizon_line("1週間後(5営業日)", recent_all["d5"]))
        lines.append(_fmt_horizon_line("2週間後(10営業日)", recent_all["d10"]))
        lines.append(_fmt_horizon_line("1か月後(20営業日)", recent_all["d20"]))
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

    def _stat_row(title, summary_dict):
        if not summary_dict or summary_dict.get("total_picks", 0) == 0:
            return f"<tr><td style='padding:6px 4px;'>{title}</td><td colspan='3' style='padding:6px 4px;color:#888;'>データ蓄積待ち</td></tr>"
        cells = []
        for key in ("d5", "d10", "d20"):
            h = summary_dict.get(key) or {}
            if h.get("count", 0) > 0:
                col = "#69f0ae" if h["avg_return"] > 0 else "#ff8a80"
                cells.append(
                    f"<td style='padding:6px 4px;text-align:right;color:{col};'>"
                    f"{h['win_rate']:.0f}% / {h['avg_return']:+.1f}%<br><span style='color:#888;font-size:0.72rem;'>({h['count']}件)</span></td>"
                )
            else:
                cells.append("<td style='padding:6px 4px;text-align:right;color:#777;'>-</td>")
        return f"<tr style='border-bottom:1px solid rgba(255,255,255,0.06);'><td style='padding:6px 4px;font-weight:bold;'>{title}</td>{''.join(cells)}</tr>"

    table_html = f"""
    <div class="card" style="border-left: 4px solid #7c4dff; margin-bottom: 14px;">
        <div style="font-weight:bold; color:#b388ff; margin-bottom:8px;">📊 推奨銘柄の自動通信簿（1週・2週・1か月後の実測）</div>
        <table style="width:100%; border-collapse:collapse; font-size:0.85rem; color:#e0e0e0;">
            <tr style="border-bottom:1px solid rgba(255,255,255,0.12); color:#9fa8da;">
                <th style="padding:6px 4px; text-align:left;">区分</th>
                <th style="padding:6px 4px; text-align:right;">1週間後(5日)</th>
                <th style="padding:6px 4px; text-align:right;">2週間後(10日)</th>
                <th style="padding:6px 4px; text-align:right;">1か月後(20日)</th>
            </tr>
            {_stat_row(f"新ロジック({v2_start}〜)", v2_all)}
            {_stat_row("直近3か月参考(旧含)", recent_all)}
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
