import os
import re
import sys
import html
import time
import json
import smtplib
import yfinance as yf
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timedelta, timezone
from scanner import scan_b_type
from watcher import analyze_watch_tickers
from report_generator import generate_files, load_previous_report
from market_calendar import get_trading_dates, get_available_price_dates
from portfolio_tracker import evaluate_portfolio, format_portfolio_email_section
from audit_tracker import (
    evaluate_past_recommendations,
    format_audit_email_section,
    format_audit_one_liner,
)
from market_pulse import collect_market_pulse, build_voice_briefing_script, load_nikkei_summary
from trusted_curator import collect_trusted_feed
from simple_analyzer import (
    load_watch_config,
    load_physical_ai_config,
    analyze_stock_group,
    format_fundamentals_text,
    scan_daily_classic_signals,
)
from monthly_feedback import (
    evaluate_monthly_signal_feedback,
    format_monthly_feedback_email,
)
from cockpit_generator import generate_cockpit_dashboard
from voice_generator import generate_voice_briefing_audio

# 日本時間のタイムゾーン設定
JST = timezone(timedelta(hours=9))

# Windows等のcp932環境での絵文字出力エラー防止
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

# 🚨【新規追加】APIキーを環境変数またはテキストファイルから読み込む
def load_api_key():
    key = os.environ.get("GEMINI_API_KEY", "")
    if not key and os.path.exists("api_key.txt"):
        with open("api_key.txt", "r", encoding="utf-8") as f:
            key = f.read().strip()
    return key

def send_email(text_body, subject=None):
    user = os.environ.get("GMAIL_USER")
    pwd = os.environ.get("GMAIL_PASSWORD")
    if not user or not pwd: return

    msg = MIMEMultipart()
    msg['Subject'] = subject if subject else f"投資戦略レポート [{datetime.now(JST).strftime('%m/%d')}]"
    msg['From'] = user
    msg['To'] = user
    msg.attach(MIMEText(text_body, 'plain', 'utf-8'))

    try:
        server = smtplib.SMTP_SSL('smtp.gmail.com', 465)
        server.login(user, pwd)
        server.send_message(msg)
        server.quit()
    except Exception:
        pass

def get_last_processed_data_date(exclude_date=None):
    """既存の履歴ファイル（public/history/*.json）から直近レポートの株価データ基準日を取得する。
    exclude_date を指定した場合は、その日付より前の直近処理日を返す（force再実行時の月替わり判定維持用）。
    """
    base_dir = os.path.dirname(os.path.abspath(__file__))
    history_dir = os.path.join(base_dir, "public", "history")
    if not os.path.exists(history_dir):
        history_dir = "public/history"
    if not os.path.exists(history_dir):
        return None
    files = sorted([f for f in os.listdir(history_dir) if f.endswith(".json")], reverse=True)
    for f_name in files:
        file_path = os.path.join(history_dir, f_name)
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            found_date = None
            if "data_date" in data and data["data_date"]:
                found_date = str(data["data_date"])[:10]
            else:
                watch_data = data.get("watch_data", [])
                for w in watch_data:
                    hist = w.get("history_data", [])
                    if hist and "time" in hist[-1]:
                        found_date = str(hist[-1]["time"])[:10]
                        break
            if not found_date:
                continue
            if exclude_date and found_date >= str(exclude_date)[:10]:
                continue
            return found_date
        except Exception:
            continue
    return None

def get_unprocessed_market_dates():
    """
    東証の営業日（日経平均ベース・個別銘柄非依存）と、分析データ供給元(yfinance)の反映状況を突き合わせ、
    処理すべき日付を判定する。

    戻り値: dict
      ready     : 今回処理する日付（yfinance反映済みで、古い順に連続しているもの）
      pending   : 営業日だが yfinance 未反映のため保留する日付
      latest    : 確定済みの最新営業日
      source    : 営業日判定に使ったソース
      reason    : 判定内容の説明
      error     : 営業日取得自体に失敗した場合のエラー文（なければ None）
    """
    last_processed = get_last_processed_data_date()
    result = {"ready": [], "pending": [], "latest": None, "source": "", "reason": "",
              "error": None, "last_processed": last_processed}
    try:
        trading_dates, source = get_trading_dates()
    except Exception as e:
        result["error"] = str(e)
        result["reason"] = f"営業日の判定に失敗しました: {e}"
        return result

    result["source"] = source
    if not trading_dates:
        result["reason"] = "確定済みの営業日が取得できませんでした。"
        return result
    result["latest"] = trading_dates[-1]

    if last_processed:
        unprocessed = [d for d in trading_dates if d > last_processed]
    else:
        unprocessed = [trading_dates[-1]]

    if not unprocessed:
        now_jst = datetime.now(JST)
        today_now = now_jst.strftime('%Y-%m-%d')
        if today_now in trading_dates:
            result["already_done"] = True
            result["reason"] = f"本日（{today_now}）分は処理済みです（重複実行のため何もしません）。"
            return result
        if now_jst.weekday() < 5 and 15 <= now_jst.hour < 20:
            result["reason"] = (
                f"新しい営業日データが確認できませんでした（確定済み最新営業日 {trading_dates[-1]} は処理済み）。"
                f"本日は休場日、または市場データの時系列反映待ちの可能性があります。"
            )
            return result
        result["reason"] = (f"新しい営業日はありません（確定済み最新営業日 {trading_dates[-1]} は処理済み）。"
                            f"本日は休場日です。")
        return result

    # ローカル保存＋差分積み重ね（Yahoo!ファイナンス日本 / yfinance）で取得可能な日付を古い順に処理する。
    # 遅延で日をまたいで翌日（次の日の開場前など）に動作した場合でも、前日分が確定していればそのまま配信する。
    available = get_available_price_dates()
    ready = []
    for d in unprocessed:
        if d in available:
            ready.append(d)
        else:
            break
    pending = unprocessed[len(ready):]
    result["ready"] = ready
    result["pending"] = pending

    if ready and not pending:
        result["reason"] = f"未処理の営業日 {len(ready)} 件を検出: {', '.join(ready)}"
    elif ready and pending:
        result["reason"] = (f"処理可能: {', '.join(ready)} / 株価時系列データ未反映のため保留: {', '.join(pending)}")
    else:
        latest_avail = max(available) if available else "取得失敗"
        result["reason"] = (f"東証は営業日（{', '.join(pending)}）ですが、Yahoo!ファイナンス（日本）の株価時系列データに未反映です"
                            f"（取得可能な最新日: {latest_avail}）。")
    return result

def _strip_html(text):
    """HTMLタグを除去し、メールで読みやすいプレーンテキストに整形する。"""
    if not text:
        return ""
    s = str(text)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"</(p|div|li|h[1-6]|ul|ol)>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"<li[^>]*>", "・", s, flags=re.IGNORECASE)
    s = re.sub(r"<[^>]+>", "", s)
    # 閉じ損ねた不完全なHTMLタグ片（例: "<div..." や末尾の "<"）を除去
    s = re.sub(r"<[^>]*$", "", s)
    s = html.unescape(s)
    lines = [ln.strip() for ln in s.splitlines()]
    cleaned = []
    for ln in lines:
        if not ln:
            continue
        cleaned.append(ln)
    return "\n".join(cleaned)


def _translate_signal_plain(sig):
    """専門用語を含むシグナル文言を、メール向けの直感的な日本語へ変換する。"""
    if not sig:
        return ""
    if "押し目拾い型" in sig:
        return "🟢 上昇中の押し目買い（長期の支え線で反発）"
    if "底打ち確認型" in sig:
        return "🔄 売られすぎからの短期反発（5日以内の反発狙い）"
    if ("聖杯" in sig) or ("一時押し目" in sig):
        return "🏆 強い上昇トレンドの一時押し目（約1か月線で反発）"
    if "N字" in sig:
        m = re.search(r"旧高値\(([^)]+)\)", sig)
        price_part = f"・旧高値{m.group(1)}" if m else ""
        return f"📐 前の高値が支えに転換（N字再上昇{price_part}）"
    if "高値更新・押し目待ち" in sig or "上昇加速型" in sig:
        return "📌 直近高値を更新（飛び乗り注意・一服待ち）"
    if "天井警戒型" in sig or "ダブルトップ" in sig:
        return "⚠️ 高値圏での反落警戒（上値が重い形）"
    if "罠警戒" in sig:
        if "当日陰線" in sig:
            return "⚠️ 始値より安く引け（当日の売り優勢）"
        if "上ヒゲ" in sig:
            return "⚠️ 上ヒゲ長く押し戻され（高値で売られた形）"
        return "⚠️ 短期の反落に注意"
    if "ゴールデンクロス" in sig:
        return "🌟 上昇トレンド転換のサイン（中期線が長期線を上抜け）"
    if "デッドクロス" in sig:
        return "⚠️ 弱気クロス発生（遅行指標のため短期反発にも注意）"
    if "前日高値抜け" in sig:
        return "📈 前日高値を上抜け"
    if "200日線上" in sig:
        return "🟩 長期上昇トレンド（200日線上）"
    if "出来高" in sig or "R/R" in sig:
        return ""
    return sig


def _suggest_holding_horizon(signals):
    """シグナル構成から実データに基づく目安保有期間を返す。"""
    joined = " ".join(signals or [])
    if "押し目拾い型" in joined:
        return "1週間〜1か月スイング向き（最安定）"
    if "底打ち確認型" in joined:
        return "5営業日以内の短期反発狙い（10日目の反落注意）"
    if ("聖杯" in joined) or ("一時押し目" in joined) or ("N字" in joined):
        return "2週間〜1か月の中期スイング向き"
    return "1週間〜数週間のスイング目安"


def _format_rr_plain(rr):
    """SL/TP/R/Rを直感的な日本語へ整形する。"""
    if not rr or not isinstance(rr, dict):
        return ""
    tp = rr.get("tp_price")
    tp_pct = rr.get("reward_pct")
    sl = rr.get("sl_price")
    sl_pct = rr.get("risk_pct")
    ratio = rr.get("rr_ratio")
    parts = []
    if tp is not None:
        parts.append(f"目標株価 {tp:,}円(+{tp_pct}%)" if tp_pct is not None else f"目標株価 {tp:,}円")
    if sl is not None:
        parts.append(f"撤退目安 {sl:,}円(-{sl_pct}%)" if sl_pct is not None else f"撤退目安 {sl:,}円")
    if ratio is not None:
        parts.append(f"損益比 損1:益{ratio}")
    return " ／ ".join(parts)


def _truncate_sentence(text, max_chars=200):
    """文の途中でぶつ切れにならないよう、句点「。」で自然に切り詰める。"""
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    last_period = cut.rfind("。")
    if last_period >= 60:
        return cut[: last_period + 1]
    return cut + "…"


def _extract_watch_outlook(ai_comment, max_chars=180):
    """監視銘柄のai_commentから見通し・判断ポイント部分だけを簡潔に抽出する。"""
    plain = _strip_html(ai_comment)
    if not plain or "【APIエラー】" in plain or len(plain.strip()) < 5:
        return ""
    for marker in ("IPPOの見通し・判断ポイント", "IPPOの分析見解"):
        if marker in plain:
            after = plain.split(marker, 1)[1].strip()
            lines = [ln for ln in after.splitlines() if ln.strip()]
            text = " ".join(lines).strip()
            if len(text) >= 5:
                return _truncate_sentence(text, max_chars=max_chars)
    joined = " ".join(plain.splitlines()).strip()
    if len(joined) < 5:
        return ""
    return _truncate_sentence(joined, max_chars=max_chars)


def _is_caution_risk_gate(scan_results):
    """日経平均200日線割れの地合い警戒リスクゲート（観察専用モード）かを決定論的に判定する。"""
    market_info = (scan_results or {}).get("market_info") or {}
    if market_info.get("risk_gate_mode") == "CAUTION_OBSERVE_ONLY":
        return True
    if market_info.get("is_above_ma200") is False:
        return True
    nk = market_info.get("nikkei_data") or {}
    if isinstance(nk, dict) and nk.get("is_above_ma200") is False:
        return True
    return "200日線下" in str(market_info.get("text", ""))


def _extract_bold_prediction(item, is_caution=False):
    """一推し候補の二視点AI審査（強気派 vs 慎重派）をメール向けに読みやすく整形する。"""
    raw = item.get("bold_prediction") or item.get("ai_comment") or ""
    plain = _strip_html(raw)
    if not plain:
        return ""
    out_lines = []
    for ln in plain.splitlines():
        if any(h in ln for h in ("チャートのポイントと今後の予測", "渾身の大大胆予測シナリオ", "大胆予測シナリオ")):
            continue
        ln = ln.replace("聖杯・20日線押し目", "約1か月線での押し目反発")
        ln = ln.replace("N字ロールリバーサル", "前の高値が支えに転換するN字上昇")
        if is_caution and re.search(r"最終判定\s*[:：].*(?:🟢|買い)", ln):
            ln = "【最終判定：🟡 様子見・観察専用（地合い警戒ゲートにより自動引き下げ）】"
        if "【最終判定：" in ln or "リスクゲート自動制御：" in ln:
            out_lines.append(ln)
            continue
        if not ln.startswith("・"):
            ln = f"・{ln}"
        out_lines.append(ln)
    return "\n".join(out_lines[:7])


def build_email_subject(scan_results, target_latest_date):
    """件名を見ただけで『買い検討／様子見／見送り／地合い警戒』が3秒で分かる件名を生成する。"""
    scan_a = (scan_results or {}).get("scan_a") or []
    is_caution = _is_caution_risk_gate(scan_results)
    short_date = target_latest_date[5:].replace("-", "/") if len(target_latest_date) >= 10 else target_latest_date
    if not scan_a:
        if is_caution:
            return f"【⚠️地合い警戒・⏸️本日は見送り】投資戦略レポート [{short_date} 終値]"
        return f"【⏸️本日は見送り】投資戦略レポート [{short_date} 終値]"
    top = scan_a[0]
    verdict = top.get("ai_verdict") or ""
    more_txt = f" 他{len(scan_a)-1}件" if len(scan_a) > 1 else ""
    if is_caution:
        if verdict == "SKIP":
            return f"【⚠️地合い警戒・🔴AI見送り】投資戦略レポート [{short_date} 終値]"
        return f"【⚠️地合い警戒・観察専用】{top['code']} {top['name']}{more_txt}｜投資レポート [{short_date}]"
    if verdict == "SKIP":
        return f"【🔴AI見送り判定】投資戦略レポート [{short_date} 終値]"
    if verdict == "GO":
        return f"【🟢買い検討あり】{top['code']} {top['name']}{more_txt}｜投資レポート [{short_date}]"
    return f"【🟡様子見候補あり】{top['code']} {top['name']}{more_txt}｜投資レポート [{short_date}]"


def _calc_watch_diff_pct(item):
    """監視銘柄の前日比(%)を返す（旧履歴JSONにprice_diff_pctが無い場合はhistory_dataから補完）。"""
    if item.get("price_diff_pct") is not None:
        return float(item["price_diff_pct"])
    price = item.get("price")
    diff = item.get("price_diff")
    if price and diff is not None:
        prev = price - diff
        if prev > 0:
            return round(diff / prev * 100.0, 2)
    return None


def _format_watch_entry(item):
    """監視銘柄1件の動き・サイン・ニュース・AI分析を見やすく整形する。"""
    if item.get("error"):
        return f"・{item['code']} {item['name']}：{item['error_msg']}"
    diff = item.get("price_diff", 0)
    diff_str = f"+{diff:,}円" if diff > 0 else (f"{diff:,}円" if diff < 0 else "±0円")
    pct = _calc_watch_diff_pct(item)
    pct_str = f" / {pct:+.1f}%" if pct is not None else ""
    pos_plain = "長期上昇帯" if item.get("position") == "200日線上" else "長期線の下"
    rsi = item.get("rsi", "-")

    p_sigs = [
        s for s in (_translate_signal_plain(x) for x in item.get("signals", []))
        if s and "長期上昇トレンド" not in s
    ]
    entry = [f"・{item['code']} {item['name']}：{item['price']:,}円（{diff_str}{pct_str} ｜ {pos_plain}・RSI {rsi}）"]
    if p_sigs:
        entry.append(f"  サイン：{' ／ '.join(p_sigs[:2])}")

    rr_txt = _format_rr_plain(item.get("risk_reward"))
    if rr_txt and any(("始値より安く" not in s and "上ヒゲ長く" not in s) for s in p_sigs):
        entry.append(f"  価格目安：{rr_txt}")

    news_list = item.get("news") or []
    if news_list:
        top_title = str(news_list[0].get("title", "")).strip()
        if top_title:
            if len(top_title) > 70:
                top_title = top_title[:70] + "…"
            entry.append(f"  ニュース：{top_title}")

    outlook = _extract_watch_outlook(item.get("ai_comment", ""), max_chars=180)
    if outlook:
        entry.append(f"  分析：{outlook}")
    else:
        entry.append("  分析：テクニカル指標は上記参照（AIコメント取得なし）")

    return "\n".join(entry)


def build_email_body(watch_results, scan_results, target_latest_date, unprocessed_dates, today_str, prev_report=None, pages_url="", portfolio_eval=None, audit_res=None):
    """冒頭3秒で結論が分かり、過去推奨の自動答え合わせと監視銘柄の動き・ニュース・分析を備えたメール本文を生成する。"""
    market_info = scan_results.get("market_info", {})
    scan_a = scan_results.get("scan_a", [])
    scan_b = scan_results.get("scan_b", [])

    lines = []
    if today_str > target_latest_date:
        lines.append(f"（※実行遅延により日をまたいでの配信となりましたが、{target_latest_date} 終値確定データを正常に分析・お届けします）\n")
    if len(unprocessed_dates) > 1:
        lines.append(f"（※未反映だった過去営業日 {', '.join(unprocessed_dates[:-1])} のデータも蓄積・保存完了しました）\n")

    # 1. 冒頭3秒サマリー（今日の結論・相場・過去通信簿）
    is_caution = _is_caution_risk_gate(scan_results)
    nk = market_info.get("nikkei_data") or {}
    nk_short = ""
    if nk.get("close"):
        diff = nk.get("diff", 0)
        sign = "+" if diff > 0 else ""
        nk_short = f"日経平均 {nk['close']:,}円（{sign}{diff:,}円）"
    m_text = market_info.get("text", "")

    if not scan_a:
        if is_caution:
            action_summary = "⏸️ 本日は買い見送り（⚠️日経200日線割れ警戒局面・厳格押し目条件クリアなし）"
        else:
            action_summary = "⏸️ 本日は買い見送り（厳格な押し目条件を満たす銘柄なし）"
    else:
        top = scan_a[0]
        verdict = top.get("ai_verdict", "WAIT")
        more_s = f" ／ 他 {len(scan_a)-1}件" if len(scan_a) > 1 else ""
        if is_caution:
            if verdict == "SKIP":
                action_summary = f"🔴 AI慎重審査により見送り推奨（⚠️日経200日線割れ警戒局面／候補：{top['code']} {top['name']}）"
            else:
                action_summary = f"⚠️ 地合い警戒：新規買い控え・観察専用（候補：{top['code']} {top['name']}{more_s}）"
        elif verdict == "GO":
            action_summary = f"🟢 買い検討候補あり（最有力：{top['code']} {top['name']}{more_s}）"
        elif verdict == "SKIP":
            action_summary = f"🔴 AI慎重審査により見送り推奨（テクニカル候補：{top['code']} {top['name']}）"
        else:
            action_summary = f"🟡 様子見候補あり（最有力：{top['code']} {top['name']}{more_s} ／ 地合い・寄り付き確認）"

    lines.append(f"【📌 今日の結論（{target_latest_date} 終値）】")
    lines.append(f"① 推奨判断：{action_summary}")
    lines.append(f"② 相場環境：{nk_short} ｜ {m_text}")
    lines.append(f"③ 過去検証：{format_audit_one_liner(audit_res)}\n")

    # 2. 今日の一推し候補 ＆ 二視点AI審査（強気派 vs 慎重派）
    if scan_a:
        if is_caution:
            lines.append("【⚠️ 地合い警戒：新規買い控え・観察専用モード（Plain-code Risk Gate）】")
            lines.append("日経平均が200日線を下回っているため、本日のA群候補（全銘柄）はコード側で「観察専用（GO禁止・WAIT上限）」へ自動制御しています。新規買いは控え、地合い回復の確認を優先してください。\n")
        top = scan_a[0]
        vol_r = top.get("vol_ratio", 1.0)
        vol_desc = f"出来高急増 {vol_r}倍" if vol_r >= 1.5 else f"出来高 {vol_r}倍（平均以上）"
        pb_pct = top.get("pullback_from_h10_pct")
        pb_desc = f" / 直近高値から-{pb_pct:.1f}%押し目" if pb_pct else ""
        plain_sigs = [s for s in (_translate_signal_plain(x) for x in top.get("signals", [])) if s and "長期上昇トレンド" not in s]
        sig_line = " ＋ ".join(plain_sigs) if plain_sigs else "厳格押し目条件クリア"
        horizon = _suggest_holding_horizon(top.get("signals", []))
        rr_line = _format_rr_plain(top.get("risk_reward"))

        lines.append("━━━━━━━━━━━━━━━━━━━━")
        lines.append(f"【🌟 今日の一推し候補】{top['code']} {top['name']}（終値 {top['price']:,}円 / {vol_desc}{pb_desc}）")
        lines.append(f"・サイン：{sig_line}（RSI {top.get('rsi', '-')}）")
        lines.append(f"・目安期間：{horizon}")
        if rr_line:
            lines.append(f"・価格目安：{rr_line}")
        if top.get("ai_verdict_capped"):
            lines.append("・リスクゲート：地合い警戒のためAI強気判定（GO）を「様子見（WAIT）」へ自動キャップ済み")
        pred_text = _extract_bold_prediction(top, is_caution=is_caution)
        if pred_text:
            lines.append("\n■ AI二視点審査（強気派 vs 慎重派）")
            lines.append(pred_text)
        lines.append("━━━━━━━━━━━━━━━━━━━━\n")

        if len(scan_a) > 1:
            if is_caution:
                lines.append(f"【🎯 その他の観察専用候補（{len(scan_a) - 1}銘柄・地合い警戒中）】")
            else:
                lines.append(f"【🎯 その他の本命候補（{len(scan_a) - 1}銘柄）】")
            for item in scan_a[1:4]:
                p_sigs = [s for s in (_translate_signal_plain(x) for x in item.get("signals", [])) if s and "長期上昇トレンド" not in s]
                s_join = " / ".join(p_sigs) if p_sigs else "厳格条件クリア"
                h_txt = _suggest_holding_horizon(item.get("signals", []))
                rr_txt = _format_rr_plain(item.get("risk_reward"))
                lines.append(f"・{item['code']} {item['name']}（終値 {item['price']:,}円 / 出来高 {item.get('vol_ratio', '-')}倍 / RSI {item.get('rsi', '-')}）")
                lines.append(f"  サイン：{s_join}（{h_txt}）")
                if rr_txt:
                    lines.append(f"  価格目安：{rr_txt}")
            lines.append("")
    else:
        lines.append("【🎯 本日の本命サイン銘柄】")
        lines.append("・厳格フィルター（出来高1.0倍以上・過熱除外・高値から2%以上押し目）を満たす銘柄はありませんでした。無理に買わず様子見が有効な日です。\n")

    # 3. 過去推奨の自動答え合わせ ＆ 本命通信簿（言いっぱなし防止）
    if audit_res:
        audit_section = format_audit_email_section(audit_res)
        if audit_section:
            lines.append(audit_section)

    # 3.5 見守り中の推奨銘柄（手動登録がある場合のみ表示）
    if portfolio_eval is not None and portfolio_eval.get("active_count", 0) > 0:
        top_pick = scan_a[0] if scan_a else None
        pf_section = format_portfolio_email_section(portfolio_eval, top_pick=top_pick)
        if pf_section:
            lines.append(pf_section)

    # 4. 監視銘柄（全銘柄の毎日の動き・ニュース・AI分析）
    active_watch = []
    other_watch = []
    for item in (watch_results or []):
        if item.get("error"):
            other_watch.append(_format_watch_entry(item))
            continue
        p_sigs = [s for s in (_translate_signal_plain(x) for x in item.get("signals", [])) if s and "長期上昇トレンド" not in s]
        major_sigs = [s for s in p_sigs if ("始値より安く" not in s and "上ヒゲ長く" not in s)]
        formatted = _format_watch_entry(item)
        if major_sigs:
            active_watch.append(formatted)
        else:
            other_watch.append(formatted)

    if active_watch:
        lines.append(f"【🔔 監視銘柄ハイライト（重要サイン点灯：{len(active_watch)}銘柄）】")
        lines.append("\n\n".join(active_watch))
        lines.append("")
    if other_watch:
        lines.append(f"【📋 監視銘柄の動き・ニュース・分析（{len(other_watch)}銘柄）】")
        lines.append("\n\n".join(other_watch))
        lines.append("")

    # 5. 参考・一服待ちの注目ログ（上位3件のみ簡潔に）
    if scan_b:
        lines.append("【👀 参考・本命除外ログ（上位3件：出来高不足・過熱・高値更新待ち等）】")
        for item in scan_b[:3]:
            p_sigs = [s for s in (_translate_signal_plain(x) for x in item.get("signals", [])) if s and "長期上昇トレンド" not in s]
            s_join = " / ".join(p_sigs[:2]) if p_sigs else "動意確認"
            lines.append(f"・{item['code']} {item['name']}（終値 {item['price']:,}円 / 出来高 {item.get('vol_ratio', '-')}倍 / RSI {item.get('rsi', '-')}）：{s_join}")
        lines.append("")

    if pages_url:
        lines.append(f"詳細チャート・過去履歴ダッシュボード：{pages_url}\n")

    return "\n".join(lines)


def check_data_completeness(watch_results, scan_results, target_date):
    """
    レポート生成・メール配信前に、当日データの取得健全性を検証するフェイルセーフ。
    大半の銘柄が未反映・取得失敗している異常状態のまま配信・履歴保存することを防ぐ。

    戻り値: (is_ok: bool, issues: list[str], summary_lines: list[str])
    """
    issues = []
    summary = []

    # 1. 日経平均（相場環境）のチェック
    market_info = (scan_results or {}).get("market_info") or {}
    nk_data = market_info.get("nikkei_data") or {}
    if not nk_data.get("close"):
        issues.append(f"日経平均の当日データ取得失敗（{market_info.get('text', '不明')}）")
        summary.append(f"・日経平均：取得失敗（{market_info.get('text', '不明')}）")
    else:
        summary.append(f"・日経平均：取得成功（終値 {nk_data.get('close'):,}円）")

    # 2. 監視銘柄のチェック（過半数がエラー・未反映なら異常）
    watch_total = len(watch_results or [])
    if watch_total > 0:
        watch_errors = [w for w in watch_results if w.get("error")]
        watch_ok = watch_total - len(watch_errors)
        summary.append(f"・監視銘柄：成功 {watch_ok}/{watch_total} 銘柄（失敗 {len(watch_errors)} 銘柄）")
        if watch_ok == 0 or (len(watch_errors) / watch_total) >= 0.5:
            err_sample = "、".join(
                f"{w.get('code')}({w.get('error_msg', 'エラー')})" for w in watch_errors[:3]
            )
            issues.append(
                f"監視銘柄の過半数が取得失敗（失敗 {len(watch_errors)}/{watch_total} 銘柄 / 例: {err_sample}）"
            )

    # 3. 市場スキャン対象（100銘柄）のチェック（当日データ取得率70%未満なら異常）
    scan_stats = (scan_results or {}).get("scan_stats") or {}
    scan_total = int(scan_stats.get("total", 0))
    if scan_total > 0:
        scan_ok = int(scan_stats.get("ok", 0))
        scan_missing = int(scan_stats.get("missing", 0))
        ok_rate = scan_ok / scan_total
        summary.append(
            f"・市場スキャン：当日データ取得 {scan_ok}/{scan_total} 銘柄（成功率 {ok_rate * 100:.1f}% / 欠損 {scan_missing} 銘柄）"
        )
        if ok_rate < 0.70:
            missing_sample = ", ".join(scan_stats.get("missing_codes", [])[:5])
            issues.append(
                f"市場スキャンの当日データ取得率が著しく低下（{scan_ok}/{scan_total} 銘柄 = {ok_rate * 100:.1f}% / 欠損例: {missing_sample}）"
            )

    return (len(issues) == 0), issues, summary


def check_cockpit_completeness(market_pulse, physical_ai_items, watch_items, target_date):
    """
    シンプルコックピット版（v4）の配信前データ完全性ガード。
    日経平均欠損、または監視＋フィジカルAI合計の過半数がエラーなら不完全配信を中止する。
    """
    issues = []
    summary = []

    nk = (market_pulse or {}).get("nikkei") or {}
    if not nk.get("ok") or not nk.get("close"):
        issues.append(f"日経平均の当日データ取得失敗（対象日: {target_date}）")
        summary.append("・日経平均：取得失敗")
    elif target_date and nk.get("date") != target_date:
        issues.append(f"日経平均の対象日未反映（期待: {target_date} / 実際: {nk.get('date')}）")
        summary.append(f"・日経平均：対象日未反映（最新 {nk.get('date')}）")
    else:
        summary.append(f"・日経平均：取得成功（終値 {nk.get('close'):,}円）")

    all_items = list(physical_ai_items or []) + list(watch_items or [])
    total = len(all_items)
    if total > 0:
        errs = [x for x in all_items if x.get("error")]
        ok_cnt = total - len(errs)
        summary.append(f"・監視＋フィジカルAI銘柄：成功 {ok_cnt}/{total}社（エラー {len(errs)}社）")
        if ok_cnt == 0 or (len(errs) / total) >= 0.5:
            sample = "、".join(f"{x.get('code')}({x.get('error_msg', 'エラー')})" for x in errs[:3])
            issues.append(f"対象銘柄の過半数が取得失敗（失敗 {len(errs)}/{total}社 / 例: {sample}）")

    return (len(issues) == 0), issues, summary


def build_cockpit_email_subject(market_pulse, target_latest_date, monthly_feedback=None):
    """コックピット版（v4）の件名を生成する（日米市場温度計＋地合い警戒を3秒判別）。"""
    short_date = target_latest_date[5:].replace("-", "/") if len(target_latest_date) >= 10 else target_latest_date
    jp_fg = (market_pulse or {}).get("japan_fear_greed") or {}
    us_fg = (market_pulse or {}).get("fear_greed") or {}
    nk = (market_pulse or {}).get("nikkei") or {}
    jp_s = jp_fg.get("score")
    us_s = us_fg.get("score", 50)
    jp_lbl = jp_fg.get("label_ja", us_fg.get("label_ja", "中立"))
    is_caution = (market_pulse or {}).get("risk_gate_mode") == "CAUTION_OBSERVE_ONLY" or (nk.get("is_above_ma200") is False)
    temp_tag = f"日{jp_s:.0f}({jp_lbl})/米{us_s:.0f}" if jp_s is not None else f"温度計{us_s:.0f}({jp_lbl})"
    m_tag = "[月次振返り付] " if (isinstance(monthly_feedback, dict) and monthly_feedback.get("is_monthly_report_day")) else ""
    if is_caution:
        return f"【⚠️地合い警戒｜{temp_tag}】{m_tag}マーケット＆フィジカルAI通信 [{short_date}]"
    return f"【🌡️{temp_tag}】{m_tag}マーケット＆フィジカルAI通信 [{short_date}]"


def _format_simple_stock_line(item, show_category=False):
    if item.get("error"):
        return f"・{item.get('code')} {item.get('name')}：{item.get('error_msg', 'データ取得待ち')}"
    diff = item.get("price_diff", 0)
    sign = "+" if diff > 0 else ""
    cat = f" [{item['category']}]" if (show_category and item.get("category")) else ""
    ma_d = item.get("ma200_diff_pct")
    ma_s = f"{item.get('position', '')}({ma_d:+.1f}%)" if ma_d is not None else item.get("position", "")
    sigs = item.get("simple_signals") or []
    sig_str = " ／ ".join(sigs) if sigs else "大きな転換サインなし"
    lines = [
        f"・{item['code']} {item['name']}{cat}：{item['price']:,}円（{sign}{diff:,}円 / {item.get('price_diff_pct', 0.0):+.1f}% ｜ {ma_s}）",
        f"  王道サイン：{sig_str}",
    ]
    fund_str = format_fundamentals_text(item.get("fundamentals"))
    if fund_str:
        lines.append(f"  基本4指標：{fund_str}")
    if item.get("ai_comment"):
        lines.append(f"  解説：{item['ai_comment']}")
    news_list = item.get("news") or []
    if news_list:
        title = str(news_list[0].get("title", "")).strip()
        if len(title) > 72:
            title = title[:72] + "…"
        if title:
            lines.append(f"  ニュース：{title}")
    return "\n".join(lines)


def build_cockpit_email_body(
    market_pulse,
    trusted_feed,
    physical_ai_items,
    watch_items,
    target_latest_date,
    unprocessed_dates,
    today_str,
    pages_url="",
    classic_signals=None,
    monthly_feedback=None,
):
    """シンプル4部構成（市場温度計＆セクター4分野／信頼発信者／フィジカルAI6社／マイ監視9社）のメール本文を生成。"""
    nk = (market_pulse or {}).get("nikkei") or {}
    fg = (market_pulse or {}).get("fear_greed") or {}
    gl = (market_pulse or {}).get("global") or {}
    sr = (market_pulse or {}).get("sector_rotation") or {}
    is_caution = (market_pulse or {}).get("risk_gate_mode") == "CAUTION_OBSERVE_ONLY" or (nk.get("is_above_ma200") is False)

    lines = []
    if today_str > target_latest_date:
        lines.append(f"（※遅延実行により日をまたぎましたが、{target_latest_date} 終値確定データでお届けします）\n")
    if len(unprocessed_dates) > 1:
        lines.append(f"（※過去営業日 {', '.join(unprocessed_dates[:-1])} の株価CSVも蓄積済み／レポート・履歴JSONは最新営業日分をお届けします）\n")

    if is_caution:
        lines.append("【⚠️ 地合い警戒：日経平均200日線割れ】")
        lines.append("長期トレンド下向き局面のため、無理な買いは控え、市場温度計と底打ち確認（ダブルボトム等）を優先してください。\n")

    # 1. 市場温度計（日米2連）・先行指標・セクターローテーション4分野
    jp_fg = (market_pulse or {}).get("japan_fear_greed") or {}
    nk_sign = "+" if nk.get("diff", 0) > 0 else ""
    lines.append(f"【🌡️ 今日の市場温度計 ＆ 先行指標（{target_latest_date} 終値）】")
    if jp_fg:
        lines.append(f"・🇯🇵 日本株 温度計：{jp_fg.get('score', 50):.1f}/100（{jp_fg.get('label_ja', '中立')}） [{jp_fg.get('basis', '')}]")
    lines.append(f"・🇺🇸 米国 Fear & Greed：{fg.get('score', 50):.1f}/100（{fg.get('label_ja', '中立')}） [{fg.get('source', '')}]")
    lines.append(f"・日経平均：{nk.get('close', 0):,}円（{nk_sign}{nk.get('diff', 0):,}円 / {nk.get('diff_pct', 0.0):+.2f}%）｜ {nk.get('status_text', '')}")

    macro_parts = []
    for k, lbl, suf in (("sp500", "S&P500", ""), ("vix", "VIX", ""), ("usdjpy", "ドル円", "円")):
        d = gl.get(k) or {}
        if d.get("ok"):
            macro_parts.append(f"{lbl} {d['price']:,.2f}{suf}({d['diff_pct']:+.1f}%)")
    if macro_parts:
        lines.append("・世界指標：" + " ／ ".join(macro_parts))

    for k, lbl in (("nvda", "🇺🇸 NVIDIA(NVDA)"), ("tsla", "🇺🇸 Tesla(TSLA)")):
        d = gl.get(k) or {}
        if d.get("ok"):
            hl = f" / {d['headline'][:48]}…" if d.get("headline") else ""
            lines.append(f"・{lbl}：${d['price']:,.2f}（{d['diff_pct']:+.1f}% ｜ {d.get('movement_note', '')}）{hl}")
    lines.append("")

    lines.append("【🔄 セクターローテーション 4分野（1週 / 1か月 / 3か月）】")
    for s in (sr.get("sectors") or []):
        lines.append(
            f"・{s['icon']} {s['name']}：1週 {s['ret_5d']:+.1f}% ／ 1か月 {s['ret_20d']:+.1f}% ／ 3か月 {s['ret_60d']:+.1f}%（200日線上 {s['above_ma200_ratio_text']}）"
        )
    if sr.get("flow_summary"):
        lines.append(f"→ {sr['flow_summary']}")
    lines.append("")

    # 情勢と見通し
    if market_pulse.get("outlook_text"):
        lines.append("【🌍 最近の情勢と見通し】")
        lines.append(market_pulse["outlook_text"])
        lines.append("")

    # 2. 信頼できる発信者 ＆ フィジカルAIトレンド
    if trusted_feed:
        lines.append("【🧠 信頼できる発信者 ＆ フィジカルAIトレンド】")
        if trusted_feed.get("trend_summary"):
            lines.append(trusted_feed["trend_summary"])
        for c in (trusted_feed.get("curators") or []):
            top_items = (c.get("items") or [])[:2]
            if top_items:
                lines.append(f"■ {c['name']}")
                for it in top_items:
                    lines.append(f"  ・{it['title']}")
        lines.append("")

    # 2.5 本日の王道サイン達成銘柄（東証プライム100社・当日初達成のみ）
    if isinstance(classic_signals, dict):
        bullish = classic_signals.get("bullish") or []
        bearish = classic_signals.get("bearish") or []
        checked = classic_signals.get("checked_count", 0)
        u_size = classic_signals.get("universe_size", 100)
        unique_hits = classic_signals.get("unique_hit_count")
        if unique_hits is None:
            unique_hits = len({x.get("code") for x in bullish + bearish if x.get("code")})
        low_coverage = u_size > 0 and checked < int(u_size * 0.7)
        lines.append(
            f"【⚡ 本日の王道サイン達成銘柄（東証プライム等 {checked}/{u_size}社確認・計{unique_hits}社：強気{len(bullish)} / 警戒{len(bearish)}）】"
        )
        if low_coverage:
            lines.append(f"※ ⚠️ 一部銘柄のデータ未取得のため参考集計です（確認済み {checked}/{u_size}社）。")
        if not bullish and not bearish:
            if low_coverage:
                lines.append(f"・確認済み {checked}/{u_size}社の範囲では、新たに王道サインを達成した銘柄はありませんでした。")
            else:
                lines.append("・本日、新たにGC/DC・W底初突破・W天井初割れを達成した銘柄はありませんでした。")
        else:
            if bullish:
                lines.append("■ 強気サイン（GC・W底初突破）")
                for it in bullish[:8]:
                    f_s = format_fundamentals_text(it.get("fundamentals"))
                    f_part = f" ｜ {f_s}" if f_s else ""
                    dual_tag = " [強気・警戒同時点灯]" if it.get("is_dual_signal") else ""
                    lines.append(
                        f"  ・{it['code']} {it['name']}：{it['price']:,}円（{it['price_diff_pct']:+.1f}% ｜ {it['position']}）："
                        f"{' / '.join(it.get('labels') or [])}{dual_tag}{f_part}"
                    )
                if len(bullish) > 8:
                    lines.append(f"  （他 {len(bullish) - 8}社はダッシュボードに掲載）")
            if bearish:
                lines.append("■ 警戒サイン（DC・W天井初割れ）")
                for it in bearish[:8]:
                    f_s = format_fundamentals_text(it.get("fundamentals"))
                    f_part = f" ｜ {f_s}" if f_s else ""
                    dual_tag = " [強気・警戒同時点灯]" if it.get("is_dual_signal") else ""
                    lines.append(
                        f"  ・{it['code']} {it['name']}：{it['price']:,}円（{it['price_diff_pct']:+.1f}% ｜ {it['position']}）："
                        f"{' / '.join(it.get('labels') or [])}{dual_tag}{f_part}"
                    )
                if len(bearish) > 8:
                    lines.append(f"  （他 {len(bearish) - 8}社はダッシュボードに掲載）")
        lines.append("")

    # 2.8 月次フィードバック（毎月最初の営業日のみメール本文へ自動挿入）
    if isinstance(monthly_feedback, dict) and monthly_feedback.get("is_monthly_report_day"):
        fb_sec = format_monthly_feedback_email(monthly_feedback)
        if fb_sec:
            lines.append(fb_sec)

    # 3. フィジカルAI 注目企業（6社）
    if physical_ai_items:
        lines.append(f"【🤖 フィジカルAI 注目企業（{len(physical_ai_items)}社・王道4サイン）】")
        lines.append("\n\n".join(_format_simple_stock_line(x, show_category=True) for x in physical_ai_items))
        lines.append("")

    # 4. マイ監視銘柄（9社）
    if watch_items:
        lines.append(f"【📋 マイ監視銘柄（{len(watch_items)}社・王道4サイン）】")
        lines.append("\n\n".join(_format_simple_stock_line(x, show_category=False) for x in watch_items))
        lines.append("")

    if pages_url:
        lines.append(f"🛰️ 常時表示コックピット（Fear & Greedメーター・グラフ・音声ブリーフィング）：\n{pages_url}\n")

    return "\n".join(lines)


def run_cockpit_v4_pipeline(
    target_latest_date,
    unprocessed_dates,
    today_str,
    gemini_api_key,
    pages_url,
    prev_processed_date=None,
):
    """シンプル・コックピット版（v4）の日次本番処理を実行する。"""
    print(f"\n🛰️ [Cockpit v4] 最新営業日 {target_latest_date} のシンプル分析を開始...")

    print("📅 日経平均CSVを最新化し、東証営業日カレンダーを確定中...")
    nikkei_summary = load_nikkei_summary(target_date=target_latest_date, fetch_online=True)
    trading_dates_set = nikkei_summary.get("trading_dates_set") or None

    print("🧠 信頼できる発信者・フィジカルAIトレンドを収集中...")
    trusted_feed = collect_trusted_feed(fetch_online=True, api_key=gemini_api_key)

    pai_cfg = load_physical_ai_config()
    print("🤖 フィジカルAI注目企業（6社）を分析中...")
    physical_ai_items = analyze_stock_group(
        pai_cfg,
        target_date=target_latest_date,
        fetch_online=True,
        api_key=gemini_api_key,
        trading_dates_set=trading_dates_set,
    )

    watch_cfg = load_watch_config()
    print("📋 マイ監視銘柄（9社）を分析中...")
    watch_items = analyze_stock_group(
        watch_cfg,
        target_date=target_latest_date,
        fetch_online=True,
        api_key=gemini_api_key,
        trading_dates_set=trading_dates_set,
    )

    extra_u = {}
    extra_u.update(pai_cfg or {})
    for k, v in (watch_cfg or {}).items():
        if k not in extra_u:
            extra_u[k] = v

    print("⚡ 東証プライム100銘柄から当日王道サイン達成銘柄をスキャン中...")
    classic_signals = scan_daily_classic_signals(
        target_date=target_latest_date,
        fetch_online=True,
        trading_dates_set=trading_dates_set,
        extra_universe=extra_u,
    )
    print(
        f"✅ 王道サインスキャン完了: {classic_signals['checked_count']}/{classic_signals['universe_size']}社確認 "
        f"（計 {classic_signals.get('unique_hit_count', 0)}社：強気 {len(classic_signals['bullish'])} / 警戒 {len(classic_signals['bearish'])} "
        f"| stale={classic_signals.get('stale_count', 0)} err={classic_signals.get('error_count', 0)}）"
    )

    print("📅 月次フィードバック（過去王道サインの1か月後答え合わせ）を集計中...")
    monthly_feedback = evaluate_monthly_signal_feedback(
        target_date=target_latest_date,
        prev_processed_date=prev_processed_date,
    )

    print("🌡️ 市場温度計・先行指標（NVDA/TSLA）・セクター4分野（24社更新込）を集計中...")
    market_pulse = collect_market_pulse(
        target_date=target_latest_date,
        fetch_online=True,
        trusted_feed=trusted_feed,
        api_key=gemini_api_key,
        nikkei_summary=nikkei_summary,
    )

    # 🛡️ 配信前データ完全性ガード
    is_ok, issues, summary = check_cockpit_completeness(
        market_pulse=market_pulse,
        physical_ai_items=physical_ai_items,
        watch_items=watch_items,
        target_date=target_latest_date,
    )
    if not is_ok:
        print(f"🚨 [ABORT] データ取得不全を検知したため配信・履歴保存を中止します ({target_latest_date}):")
        for msg in issues:
            print(f"   - {msg}")
        alert_subject = f"⚠️【取得異常・配信中止】株価データ取得不全のためレポート中止 [{target_latest_date}]"
        alert_body = (
            f"本日対象（{target_latest_date} 終値）の株価データ取得で異常を検知したため中止しました。\n\n"
            + "【検知された異常】\n" + "\n".join(f"・{m}" for m in issues)
            + "\n\n【取得状況サマリー】\n" + "\n".join(summary)
            + f"\n・実行時刻（JST）：{datetime.now(JST).strftime('%Y-%m-%d %H:%M')}\n"
        )
        send_email(alert_body, subject=alert_subject)
        sys.exit(1)

    voice_script = build_voice_briefing_script(
        market_pulse,
        trusted_feed=trusted_feed,
        physical_ai_items=physical_ai_items,
        watch_items=watch_items,
        classic_signals=classic_signals,
    )

    print("🎙️ Gemini 3.8 TTS（Sulafat）で自然音声ブリーフィングを生成中...")
    voice_audio = generate_voice_briefing_audio(
        script_text=voice_script,
        api_key=gemini_api_key,
        output_dir="public",
        data_date=target_latest_date,
    )
    if not voice_audio.get("ok"):
        print(f"⚠️ Gemini自然音声生成をスキップ（ブラウザ音声へフォールバック）: {voice_audio.get('reason')}")

    print("📊 コックピット型ダッシュボードを生成中...")
    generate_cockpit_dashboard(
        market_pulse=market_pulse,
        trusted_feed=trusted_feed,
        physical_ai_items=physical_ai_items,
        watch_items=watch_items,
        voice_script=voice_script,
        data_date=target_latest_date,
        output_dir="public",
        classic_signals=classic_signals,
        monthly_feedback=monthly_feedback,
        voice_audio=voice_audio,
    )
    print(f"✅ コックピット生成完了: public/index.html (基準日: {target_latest_date})")

    print("📧 シンプル版メールを配信準備中...")
    body = build_cockpit_email_body(
        market_pulse=market_pulse,
        trusted_feed=trusted_feed,
        physical_ai_items=physical_ai_items,
        watch_items=watch_items,
        target_latest_date=target_latest_date,
        unprocessed_dates=unprocessed_dates,
        today_str=today_str,
        pages_url=pages_url,
        classic_signals=classic_signals,
        monthly_feedback=monthly_feedback,
    )
    subject = build_cockpit_email_subject(market_pulse, target_latest_date, monthly_feedback=monthly_feedback)
    send_email(body, subject=subject)
    print("🎉 [SUCCESS] コックピット版（v4）の全処理が完了しました！")


def main():
    today_str = datetime.now(JST).strftime('%Y-%m-%d')
    gemini_api_key = load_api_key()
    
    force_run = os.environ.get("FORCE_RUN", "").lower() in ["true", "1"] or ("--force" in sys.argv)
    legacy_mode = os.environ.get("LEGACY_SCAN_MODE", "").lower() in ["true", "1"] or ("--legacy" in sys.argv)
    
    status = get_unprocessed_market_dates()
    unprocessed_dates = status["ready"]
    latest_date = status["latest"]
    reason = status["reason"]
    print(f"🗓️ 営業日判定ソース: {status['source'] or '取得失敗'}")
    print(f"🗓️ 前回処理済み: {status['last_processed']} / 確定済み最新営業日: {latest_date}")
    print(f"🗓️ 判定: {reason}")
    
    if force_run and not unprocessed_dates and latest_date and not status["pending"]:
        print(f"⚡ [FORCE] 強制実行フラグが有効です。最新営業日（{latest_date}）でレポート生成・メール送信を実行します。")
        unprocessed_dates = [latest_date]
    elif not unprocessed_dates and status.get("already_done"):
        print(f"✅ [DONE] {reason}")
        sys.exit(0)
    elif not unprocessed_dates:
        if status["error"]:
            subject = f"⚠️【判定エラー】株価データ処理スキップ [{today_str}]"
        elif status["pending"]:
            subject = f"⏳【データ未反映】株価データ処理を保留 [{today_str}]"
        else:
            subject = f"💤【休場日】株価データ処理スキップ [{today_str}]"
        body = f"本日（{today_str}）の株価データ分析・配信をスキップしました。\n\n"
        body += f"【理由】\n{reason}\n\n"
        body += "【判定の詳細】\n"
        body += f"・営業日判定ソース：{status['source'] or '取得失敗'}\n"
        body += f"・確定済み最新営業日：{latest_date or '不明'}\n"
        body += f"・前回処理済みデータ日：{status['last_processed'] or 'なし'}\n"
        if status["pending"]:
            body += f"・保留中の営業日：{', '.join(status['pending'])}\n"
        body += f"・実行時刻（JST）：{datetime.now(JST).strftime('%Y-%m-%d %H:%M')}\n\n"
        if status["pending"]:
            body += "保留した営業日は、次回実行時にデータ反映を確認して自動で補完（バックフィル）します。\n"
        print(f"🛑 [SKIP] {reason}")
        send_email(body, subject=subject)
        sys.exit(0)

    print(f"🚀 [START] 株価分析システム 本番バッチ処理を開始します... ({'旧v2/v3スキャンモード' if legacy_mode else 'シンプルコックピットv4モード'})")
    print(f"📋 処理対象の未処理営業日: {unprocessed_dates}")

    repo_path = os.environ.get("GITHUB_REPOSITORY", "satoshi0744/Stock-analysis-system")
    username = repo_path.split('/')[0] if '/' in repo_path else ""
    repo_name = repo_path.split('/')[1] if '/' in repo_path else ""
    pages_url = f"https://{username}.github.io/{repo_name}/"

    if not legacy_mode:
        # 過去未処理営業日があればローカルCSVを先に最新化してから最新営業日コックピットを生成
        target_latest_date = unprocessed_dates[-1]
        prev_before_target = get_last_processed_data_date(exclude_date=target_latest_date)
        run_cockpit_v4_pipeline(
            target_latest_date=target_latest_date,
            unprocessed_dates=unprocessed_dates,
            today_str=today_str,
            gemini_api_key=gemini_api_key,
            pages_url=pages_url,
            prev_processed_date=prev_before_target,
        )
        return

    # === 以下、旧v2/v3スキャンモード（LEGACY_SCAN_MODE=1 / --legacy 時のみ稼働・財産として完全温存） ===
    # 1. 過去の未処理営業日がある場合は順次バックフィル（履歴JSONのみ生成）
    if len(unprocessed_dates) > 1:
        for past_date in unprocessed_dates[:-1]:
            print(f"\n📦 [Backfill] 過去日 {past_date} のデータ積み上げ処理中...")
            past_watch = analyze_watch_tickers(target_date_str=past_date)
            past_scan = scan_b_type(target_date_str=past_date, api_key="") # 過去分はAPI制限回避のため定型文
            generate_files(past_watch, past_scan, data_date=past_date)
            print(f"✅ [Backfill] {past_date} の履歴JSON保存完了")
            time.sleep(2)

    # 2. 最新営業日の本番分析を実行
    target_latest_date = unprocessed_dates[-1]
    print(f"\n🌟 [Latest] 最新営業日 {target_latest_date} の本番分析を開始...")
    
    print("\n🔍 監視銘柄の分析を開始...")
    watch_results = analyze_watch_tickers(target_date_str=target_latest_date)
    print(f"✅ 監視銘柄の分析完了: {len(watch_results)}銘柄")

    print("\n🔍 市場全体のスキャンを開始...")
    scan_results = scan_b_type(target_date_str=target_latest_date, api_key=gemini_api_key)
    print(f"✅ スキャン完了: A群 {len(scan_results['scan_a'])}銘柄 / B群 {len(scan_results['scan_b'])}銘柄")

    # 🛡️ 異常検知ガード: 大半の銘柄が未反映・取得失敗している場合は不完全レポートを配信・保存しない
    is_complete, completeness_issues, completeness_summary = check_data_completeness(
        watch_results=watch_results,
        scan_results=scan_results,
        target_date=target_latest_date,
    )
    if not is_complete:
        print(f"🚨 [ABORT] データ取得不全を検知したため、レポート配信・履歴保存を中止します ({target_latest_date}):")
        for issue in completeness_issues:
            print(f"   - {issue}")
        alert_subject = f"⚠️【取得異常・配信中止】株価データ取得不全のためレポート中止 [{target_latest_date}]"
        alert_body = (
            f"本日対象（{target_latest_date} 終値）の株価データ取得において異常な欠損を検知したため、\n"
            f"不完全なレポートの配信および履歴保存を中止しました。\n\n"
            f"【検知された異常】\n"
            + "\n".join(f"・{msg}" for msg in completeness_issues)
            + "\n\n【取得状況サマリー】\n"
            + "\n".join(completeness_summary)
            + f"\n・実行時刻（JST）：{datetime.now(JST).strftime('%Y-%m-%d %H:%M')}\n\n"
            + "※この状態は履歴に「処理済み」として保存されていません。原因（データ供給元の一時障害・アクセス制限等）が解消され次第、再実行すれば正常なレポートが生成・配信されます。\n"
        )
        send_email(alert_body, subject=alert_subject)
        sys.exit(1)

    print("\n📊 ダッシュボードの生成を開始...")
    os.makedirs("public", exist_ok=True)
    prev_report = load_previous_report(exclude_date=target_latest_date)

    audit_res = None
    try:
        audit_res = evaluate_past_recommendations(target_date=target_latest_date)
    except Exception as e:
        print(f"⚠️ 過去推奨の自動答え合わせ集計をスキップしました: {e}")

    generate_files(watch_results, scan_results, prev_report=prev_report, data_date=target_latest_date, audit_res=audit_res)
    print(f"✅ ダッシュボード生成完了: public/index.html (データ基準日: {target_latest_date})")
    
    print("\n📧 メール配信準備中...")
    repo_path = os.environ.get("GITHUB_REPOSITORY", "your-username/your-repo")
    username = repo_path.split('/')[0] if '/' in repo_path else ""
    repo_name = repo_path.split('/')[1] if '/' in repo_path else ""
    pages_url = f"https://{username}.github.io/{repo_name}/"

    portfolio_eval = None
    try:
        portfolio_eval = evaluate_portfolio(
            watch_results=watch_results,
            scan_results=scan_results,
            target_date=target_latest_date,
        )
    except Exception as e:
        print(f"⚠️ 見守り銘柄の評価をスキップしました: {e}")

    body = build_email_body(
        watch_results=watch_results,
        scan_results=scan_results,
        target_latest_date=target_latest_date,
        unprocessed_dates=unprocessed_dates,
        today_str=today_str,
        prev_report=prev_report,
        pages_url=pages_url,
        portfolio_eval=portfolio_eval,
        audit_res=audit_res,
    )
    subject = build_email_subject(scan_results, target_latest_date)
    send_email(body, subject=subject)
    
    print("\n🎉 [SUCCESS] すべての処理が正常に完了し、メール送信を予約しました！")

if __name__ == "__main__":
    main()