"""
見守り銘柄（継続追跡ポートフォリオ）の管理・騰落計算モジュール。

設計方針:
- ユーザーが「見守る」と決めた推奨銘柄を `tracking_portfolio.json` に永続保存する。
- ユーザーデータ不可侵の原則に基づき、システムが勝手に登録銘柄を削除・初期化しない。
- 登録銘柄数が `review_threshold`（デフォルト10銘柄）を超えた場合、
  メールや対話で見直し（棚卸し）を提案するフラグと整理候補を返す。
"""
import json
import os
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PORTFOLIO_PATH = os.path.join(BASE_DIR, "tracking_portfolio.json")

DEFAULT_PORTFOLIO = {
    "review_threshold": 10,
    "max_recommended": 30,
    "active": [],
    "archived": [],
}


def load_portfolio(path=None):
    """見守りリストを読み込む。ファイルが存在しない場合のみ初期構造を返す。"""
    target = path or PORTFOLIO_PATH
    if not os.path.exists(target):
        return {
            "review_threshold": 10,
            "max_recommended": 30,
            "active": [],
            "archived": [],
        }
    with open(target, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("tracking_portfolio.json の形式が不正です")
    data.setdefault("review_threshold", 10)
    data.setdefault("max_recommended", 30)
    data.setdefault("active", [])
    data.setdefault("archived", [])
    return data


def save_portfolio(data, path=None):
    """見守りリストをUTF-8整形JSONで保存する。"""
    target = path or PORTFOLIO_PATH
    with open(target, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _lookup_latest_close_csv(code, target_date=None):
    """data/prices/{code}.csv から指定日（または最新日）の終値と日付を取得する。"""
    clean = str(code).replace("^", "").replace(".T", "").strip()
    csv_path = os.path.join(BASE_DIR, "data", "prices", f"{clean}.csv")
    if not os.path.exists(csv_path):
        return None, None
    last_date, last_close = None, None
    try:
        with open(csv_path, "r", encoding="utf-8-sig") as f:
            next(f, None)  # skip header
            for line in f:
                parts = line.strip().split(",")
                if len(parts) < 5:
                    continue
                d = parts[0][:10]
                if target_date and d > target_date:
                    break
                try:
                    c = float(parts[4])
                except ValueError:
                    continue
                last_date, last_close = d, c
    except Exception:
        return None, None
    return last_date, last_close


def _calc_elapsed_days(rec_date_str, cur_date_str):
    try:
        d1 = datetime.strptime(rec_date_str[:10], "%Y-%m-%d")
        d2 = datetime.strptime(cur_date_str[:10], "%Y-%m-%d")
        return max(0, (d2 - d1).days)
    except Exception:
        return None


def evaluate_portfolio(watch_results=None, scan_results=None, target_date=None, portfolio=None):
    """
    見守り中銘柄の現在値・推奨日からの騰落率・値幅・ステータス・見直し要否を算出する。
    """
    pf = portfolio if portfolio is not None else load_portfolio()
    active_list = pf.get("active", [])
    threshold = int(pf.get("review_threshold", 10))

    # 当日スキャン・監視結果から終値マップを構築
    today_map = {}
    for item in (watch_results or []):
        if item.get("code") and item.get("price") and not item.get("error"):
            today_map[str(item["code"])] = float(item["price"])
    if isinstance(scan_results, dict):
        for bucket in ("scan_a", "scan_b"):
            for item in (scan_results.get(bucket) or []):
                if item.get("code") and item.get("price"):
                    today_map[str(item["code"])] = float(item["price"])

    evaluated = []
    review_candidates = []

    for rec in active_list:
        code = str(rec.get("code", "")).replace(".T", "").strip()
        name = rec.get("name", code)
        rec_date = str(rec.get("recommended_date", ""))[:10]
        rec_price = float(rec.get("recommended_price") or 0)
        tp = rec.get("target_price")
        sl = rec.get("stop_loss_price")

        cur_price = today_map.get(code)
        price_date = target_date
        if cur_price is None:
            csv_date, csv_close = _lookup_latest_close_csv(code, target_date=target_date)
            if csv_close is not None:
                cur_price = csv_close
                price_date = csv_date

        diff_yen = None
        diff_pct = None
        status_tag = "データ待機"
        review_reason = None

        if cur_price is not None and rec_price > 0:
            diff_yen = round(cur_price - rec_price, 1)
            diff_pct = round((cur_price - rec_price) / rec_price * 100.0, 2)
            if tp is not None and cur_price >= float(tp):
                status_tag = "🎯 目標株価に到達"
                review_reason = "目標株価に到達（利確・卒業候補）"
            elif sl is not None and cur_price <= float(sl):
                status_tag = "⚠️ 撤退目安を下回り"
                review_reason = "撤退目安割れ（損切り・見直し候補）"
            elif diff_pct >= 2.0:
                status_tag = "📈 順調に上昇"
            elif diff_pct <= -2.0:
                status_tag = "📉 調整中"
            else:
                status_tag = "➖ もみ合い"

        elapsed = _calc_elapsed_days(rec_date, price_date or target_date or "") if rec_date else None
        if review_reason is None and elapsed is not None and elapsed >= 30 and diff_pct is not None and abs(diff_pct) < 3.0:
            review_reason = f"推奨から{elapsed}日経過・動き乏しい（入替候補）"

        row = {
            "code": code,
            "name": name,
            "recommended_date": rec_date,
            "recommended_price": rec_price,
            "current_price": cur_price,
            "price_date": price_date,
            "diff_yen": diff_yen,
            "diff_pct": diff_pct,
            "elapsed_days": elapsed,
            "target_price": tp,
            "stop_loss_price": sl,
            "status_tag": status_tag,
            "review_reason": review_reason,
            "reason": rec.get("reason", ""),
        }
        evaluated.append(row)
        if review_reason:
            review_candidates.append(row)

    active_count = len(evaluated)
    over_threshold = active_count > threshold

    return {
        "active_count": active_count,
        "review_threshold": threshold,
        "over_threshold": over_threshold,
        "needs_review": over_threshold or len(review_candidates) > 0,
        "items": evaluated,
        "review_candidates": review_candidates,
    }


def format_portfolio_email_section(eval_res, top_pick=None):
    """メール本文に挿入する「見守り中銘柄の推移」セクションを生成する。"""
    if not eval_res:
        return ""

    items = eval_res.get("items", [])
    active_count = eval_res.get("active_count", 0)
    threshold = eval_res.get("review_threshold", 10)
    over_threshold = eval_res.get("over_threshold", False)
    review_candidates = eval_res.get("review_candidates", [])

    lines = []
    if active_count > 0:
        lines.append(f"【📈 見守り中の推奨銘柄（現在 {active_count}銘柄）】")
        if over_threshold:
            lines.append(f"🔔 見守り銘柄が {active_count}件 になり目安（{threshold}銘柄）を超えました。そろそろ見直しませんか？")
        for it in items:
            rec_d = it["recommended_date"][5:].replace("-", "/") if len(it["recommended_date"]) >= 10 else it["recommended_date"]
            rec_p = f"{int(round(it['recommended_price'])):,}円"
            if it["current_price"] is not None and it["diff_pct"] is not None:
                cur_p = f"{int(round(it['current_price'])):,}円"
                sign_p = "+" if it["diff_pct"] > 0 else ""
                sign_y = "+" if it["diff_yen"] > 0 else ""
                yen_s = f"{sign_y}{int(round(it['diff_yen'])):,}円"
                days_s = f" / {it['elapsed_days']}日経過" if it["elapsed_days"] is not None else ""
                lines.append(
                    f"・{it['code']} {it['name']}（{rec_d}推奨 {rec_p} → 現在 {cur_p} / {sign_p}{it['diff_pct']:.1f}%・{yen_s}{days_s}）[{it['status_tag']}]"
                )
            else:
                lines.append(f"・{it['code']} {it['name']}（{rec_d}推奨 {rec_p} → 現在値取得待ち）")
        if review_candidates:
            cand_names = "、".join(f"{c['name']}({c['review_reason']})" for c in review_candidates[:3])
            lines.append(f"  💡 見直し候補：{cand_names}")
        lines.append("")

    # 今日の一推し銘柄がまだ見守りリストに入っていない場合、追加確認の誘導を添える
    if top_pick and top_pick.get("code"):
        active_codes = {it["code"] for it in items}
        if str(top_pick["code"]) not in active_codes:
            lines.append(
                f"💬 今日の一推し「{top_pick['code']} {top_pick.get('name', '')}」を見守りリストに追加して推移を追いかけますか？"
            )
            lines.append("   （Antigravityで「今日の相場」「株価」などと話しかけると、そのまま相談・登録できます）\n")

    return "\n".join(lines)
