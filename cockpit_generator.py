"""
常時ディスプレイ表示・音声ブリーフィング対応 コックピット型シンプルダッシュボード生成モジュール（v4）。

特徴:
- 既存の report_generator.py（旧v2/v3資産）を一切破壊せず独立稼働。
- 上部コックピット3連パネル:
    1. Fear & Greed Index 半円メーターグラフ（完全無料・インラインSVG）
    2. セクターローテーション 4分野グラフ（1週/1か月/3か月切替横棒グラフ＋資金シフト自動判定）
    3. 主要指数・米国フィジカルAI先行指標（NVDA/TSLA）＆ Web Speech API 音声ブリーフィング操作盤
- 信頼できる発信者（中島聡氏・ものづくり太郎氏・業界ニュース）パネル
- フィジカルAI注目企業（6社）＆ マイ監視銘柄（9社）の王道4サインカード＋ローソク足チャート
- 履歴JSON（public/history/YYYY-MM-DD.json, public/report.json）は既存キー（data_date, watch_data）を保持。
"""
import html as html_lib
import json
import math
import os
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))


def _esc(val):
    return html_lib.escape(str(val if val is not None else ""), quote=True)


def _safe_href(url):
    u = str(url or "").strip()
    if u.startswith("https://") or u.startswith("http://"):
        return _esc(u)
    return "#"


def _build_fear_greed_svg(score, label_ja, color):
    """0〜100 の Fear & Greed Index を直感的な半円メーターグラフ（インラインSVG）として描画する。"""
    try:
        s = max(0.0, min(100.0, float(score)))
    except (TypeError, ValueError):
        s = 50.0

    # 半円ゲージ（中心 140, 125 / 半径 92 / 180度=左端0 -> 0度=右端100）
    cx, cy, r = 140.0, 125.0, 92.0

    def _pt(pct, rad=r):
        ang = math.radians(180.0 - (pct / 100.0) * 180.0)
        return cx + rad * math.cos(ang), cy - rad * math.sin(ang)

    def _arc(p1, p2, stroke_col):
        x1, y1 = _pt(p1)
        x2, y2 = _pt(p2)
        return (
            f'<path d="M {x1:.1f} {y1:.1f} A {r:.1f} {r:.1f} 0 0 1 {x2:.1f} {y2:.1f}" '
            f'fill="none" stroke="{stroke_col}" stroke-width="18" stroke-linecap="butt" />'
        )

    segs = [
        _arc(0, 25, "#ef5350"),    # 極度の恐怖
        _arc(25, 45, "#ff8a65"),   # 恐怖
        _arc(45, 55, "#ffd54f"),   # 中立
        _arc(55, 75, "#81c784"),   # 強欲
        _arc(75, 100, "#26a69a"),  # 極度の強欲
    ]
    nx, ny = _pt(s, rad=r - 12.0)

    return f"""
    <svg viewBox="0 0 280 158" style="width:100%; max-width:290px; display:block; margin:0 auto;" role="img" aria-label="Fear and Greed Index {s:.0f}">
        {''.join(segs)}
        <line x1="{cx:.1f}" y1="{cy:.1f}" x2="{nx:.1f}" y2="{ny:.1f}" stroke="#ffffff" stroke-width="3.5" stroke-linecap="round" />
        <circle cx="{cx:.1f}" cy="{cy:.1f}" r="7" fill="#ffffff" stroke="#0d1117" stroke-width="2" />
        <text x="26" y="146" fill="#ef9a9a" font-size="10" text-anchor="start">0 恐怖</text>
        <text x="140" y="20" fill="#ffe082" font-size="10" text-anchor="middle">50 中立</text>
        <text x="254" y="146" fill="#80cbc4" font-size="10" text-anchor="end">100 強欲</text>
        <text x="140" y="106" fill="#ffffff" font-size="30" font-weight="bold" text-anchor="middle">{s:.0f}</text>
        <text x="140" y="148" fill="{_esc(color)}" font-size="13" font-weight="bold" text-anchor="middle">{_esc(label_ja)}</text>
    </svg>
    """


def _render_stock_card(item, prefix, is_physical_ai=False):
    """王道4サイン＋企業ニュース＋シンプルチャートを備えた銘柄カードHTMLを生成する。"""
    code = _esc(item.get("code", ""))
    name = _esc(item.get("name", ""))
    if item.get("error"):
        return f"""
        <div class="stock-card">
            <div class="stock-head">
                <div><span class="stock-code">{code}</span> <strong class="stock-name">{name}</strong></div>
            </div>
            <div style="color:#8b949e; font-size:0.88rem; margin-top:8px;">⚠️ {_esc(item.get('error_msg', 'データ取得待ち'))}</div>
        </div>
        """

    price = item.get("price", 0)
    diff = item.get("price_diff", 0)
    diff_pct = item.get("price_diff_pct", 0.0)
    diff_cls = "num-up" if diff > 0 else ("num-down" if diff < 0 else "num-even")
    diff_sign = "+" if diff > 0 else ""

    is_above = item.get("is_above_ma200")
    pos_badge_cls = "b-up" if is_above is True else ("b-down" if is_above is False else "b-muted")
    ma200_d = item.get("ma200_diff_pct")
    ma200_txt = f"{item.get('position', '')} ({ma200_d:+.1f}%)" if ma200_d is not None else item.get("position", "")

    mid_c = item.get("mid_cross") or {}
    long_c = item.get("long_cross") or {}
    ret_20d = item.get("ret_20d")
    ret_20_txt = f"1か月 {ret_20d:+.1f}%" if ret_20d is not None else ""

    cat_html = ""
    if is_physical_ai and item.get("category"):
        cat_html = f'<span class="badge b-theme">🤖 {_esc(item["category"])}</span>'

    sig_badges = []
    for s in (item.get("simple_signals") or []):
        cls = "b-gc" if ("GC" in s or "ダブルボトム" in s) else "b-dc"
        sig_badges.append(f'<span class="badge {cls}">{_esc(s)}</span>')
    if not sig_badges:
        sig_badges.append(
            f'<span class="badge b-muted">中期(25×75): {_esc(mid_c.get("trend", "-"))} ／ 長期(50×200): {_esc(long_c.get("trend", "-"))}</span>'
        )

    news_html = ""
    news_list = item.get("news") or []
    if news_list:
        li_items = "".join(
            f'<li><a href="{_safe_href(n.get("link"))}" target="_blank" rel="noopener noreferrer">{_esc(n.get("title", ""))}</a></li>'
            for n in news_list[:3]
        )
        news_html = f'<ul class="news-list">{li_items}</ul>'

    ai_comment = _esc(item.get("ai_comment", ""))
    comment_html = f'<div class="stock-comment">{ai_comment}</div>' if ai_comment else ""

    # 基本4指標（PER・PBR・ROE・配当利回り：1つ以上取得できた場合のみ静かに1行表示）
    fund = item.get("fundamentals") if isinstance(item.get("fundamentals"), dict) else {}
    fund_items = []
    if fund.get("per") is not None:
        fund_items.append(f'<span><span class="f-lbl">PER</span> <strong>{float(fund["per"]):.1f}倍</strong></span>')
    if fund.get("pbr") is not None:
        fund_items.append(f'<span><span class="f-lbl">PBR</span> <strong>{float(fund["pbr"]):.2f}倍</strong></span>')
    if fund.get("roe") is not None:
        fund_items.append(f'<span><span class="f-lbl">ROE</span> <strong>{float(fund["roe"]):.1f}%</strong></span>')
    if fund.get("div_yield") is not None:
        fund_items.append(f'<span><span class="f-lbl">配当</span> <strong style="color:#7ee787;">{float(fund["div_yield"]):.2f}%</strong></span>')
    fund_html = f'<div class="fund-row">📊 {"".join(fund_items)}</div>' if fund_items else ""

    chart_id = f"chart-{prefix}-{code}"
    legend_id = f"legend-{prefix}-{code}"

    return f"""
    <div class="stock-card">
        <div class="stock-head">
            <div>
                <span class="stock-code">{code}</span>
                <strong class="stock-name">{name}</strong>
                {cat_html}
            </div>
            <div style="text-align:right;">
                <span class="stock-price">{price:,}円</span>
                <span class="{diff_cls}">{diff_sign}{diff:,}円 ({diff_pct:+.1f}%)</span>
            </div>
        </div>
        <div class="badge-row">
            <span class="badge {pos_badge_cls}">{_esc(ma200_txt)}</span>
            {''.join(sig_badges)}
            {f'<span class="badge b-muted">{_esc(ret_20_txt)}</span>' if ret_20_txt else ''}
        </div>
        {fund_html}
        {comment_html}
        <div class="chart-wrap">
            <div id="{legend_id}" class="chart-legend"></div>
            <div id="{chart_id}" class="chart-canvas"></div>
        </div>
        {news_html}
        <div class="card-links">
            <a href="https://finance.yahoo.co.jp/quote/{code}.T" target="_blank" rel="noopener noreferrer">📊 Yahoo</a>
            <a href="https://kabutan.jp/stock/?code={code}" target="_blank" rel="noopener noreferrer">🔎 株探</a>
            <a href="https://jp.tradingview.com/chart/?symbol=TSE:{code}" target="_blank" rel="noopener noreferrer">📈 TV</a>
            <a href="https://www.buffett-code.com/company/{code}/" target="_blank" rel="noopener noreferrer">📑 バフェット</a>
            <a href="https://irbank.net/{code}" target="_blank" rel="noopener noreferrer">🏢 IR BANK</a>
            <a href="https://karauri.net/{code}/" target="_blank" rel="noopener noreferrer">📉 空売り</a>
        </div>
    </div>
    """


def _safe_num(val):
    """数値を安全に float へ変換する（None・非数値・NaN/Inf は None を返す）。"""
    if val is None or val == "":
        return None
    try:
        v = float(val)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _render_classic_signals_section(classic_signals):
    """東証プライム100銘柄の当日初達成サイン（GC/DC・W底初突破・W天井初割れ）パネルHTMLを生成する。"""
    if not isinstance(classic_signals, dict):
        return ""
    bullish = classic_signals.get("bullish") or []
    bearish = classic_signals.get("bearish") or []
    checked = int(_safe_num(classic_signals.get("checked_count")) or 0)
    u_size = int(_safe_num(classic_signals.get("universe_size")) or 100)
    unique_hits = classic_signals.get("unique_hit_count")
    if unique_hits is None:
        unique_hits = len({x.get("code") for x in bullish + bearish if x.get("code")})
    low_coverage = u_size > 0 and checked < int(u_size * 0.7)

    def _sig_item_html(it, is_bull):
        code = _esc(it.get("code", ""))
        name = _esc(it.get("name", ""))
        price_num = _safe_num(it.get("price"))
        price_str = f"{int(round(price_num)):,}円" if price_num is not None else "---"
        dp = _safe_num(it.get("price_diff_pct"))
        if dp is None:
            dp_cls, dp_str = "num-even", "---"
        else:
            dp_cls = "num-up" if dp > 0 else ("num-down" if dp < 0 else "num-even")
            dp_str = f"{dp:+.1f}%"
        pos_cls = "b-up" if it.get("is_above_ma200") is True else ("b-down" if it.get("is_above_ma200") is False else "b-muted")
        sig_cls = "b-gc" if is_bull else "b-dc"
        sig_badges = "".join(f'<span class="badge {sig_cls}">{_esc(lb)}</span>' for lb in (it.get("labels") or []))
        dual_badge = '<span class="badge b-warn">⚖️ 強気・警戒同時点灯</span>' if it.get("is_dual_signal") else ""

        fund = it.get("fundamentals") if isinstance(it.get("fundamentals"), dict) else {}
        f_parts = []
        v_per = _safe_num(fund.get("per"))
        v_pbr = _safe_num(fund.get("pbr"))
        v_roe = _safe_num(fund.get("roe"))
        v_div = _safe_num(fund.get("div_yield"))
        if v_per is not None:
            f_parts.append(f"PER {v_per:.1f}倍")
        if v_pbr is not None:
            f_parts.append(f"PBR {v_pbr:.2f}倍")
        if v_roe is not None:
            f_parts.append(f"ROE {v_roe:.1f}%")
        if v_div is not None:
            f_parts.append(f"配当 {v_div:.2f}%")
        f_html = f'<div style="font-size:0.75rem; color:#8b949e; margin-top:4px;">📊 {_esc(" ／ ".join(f_parts))}</div>' if f_parts else ""

        border_col = "#2ea043" if is_bull else "#f85149"
        return f"""
        <div class="sig-card" style="border-left: 3px solid {border_col};">
            <div style="display:flex; justify-content:space-between; align-items:baseline; flex-wrap:wrap; gap:6px;">
                <div><span class="stock-code">{code}</span> <strong style="color:#fff;">{name}</strong></div>
                <div><strong style="color:#fff;">{price_str}</strong> <span class="{dp_cls}">({dp_str})</span></div>
            </div>
            <div class="badge-row" style="margin:6px 0 4px 0;">
                {sig_badges}
                {dual_badge}
                <span class="badge {pos_cls}">{_esc(it.get('position', ''))}</span>
            </div>
            {f_html}
            <div class="card-links" style="margin-top:6px;">
                <a href="https://finance.yahoo.co.jp/quote/{code}.T" target="_blank" rel="noopener noreferrer">Yahoo</a>
                <a href="https://kabutan.jp/stock/?code={code}" target="_blank" rel="noopener noreferrer">株探</a>
                <a href="https://jp.tradingview.com/chart/?symbol=TSE:{code}" target="_blank" rel="noopener noreferrer">TV</a>
                <a href="https://www.buffett-code.com/company/{code}/" target="_blank" rel="noopener noreferrer">バフェット</a>
                <a href="https://irbank.net/{code}" target="_blank" rel="noopener noreferrer">IR BANK</a>
                <a href="https://karauri.net/{code}/" target="_blank" rel="noopener noreferrer">空売り</a>
            </div>
        </div>
        """

    warn_html = ""
    if low_coverage:
        warn_html = (
            f'<div style="background:rgba(210,153,34,0.14); border:1px solid #d29922; color:#ffd54f; '
            f'border-radius:6px; padding:8px 10px; margin-bottom:10px; font-size:0.82rem;">'
            f'⚠️ 一部銘柄のデータ未取得のため参考集計です（確認済み {checked}/{u_size}社）。</div>'
        )

    if not bullish and not bearish:
        empty_msg = (
            f"確認済み {checked}/{u_size}社の範囲では、新たに王道サインを達成した銘柄はありませんでした。"
            if low_coverage
            else "本日、新たに王道サイン（GC/DC・W底初突破・W天井初割れ）を達成した銘柄はありませんでした。"
        )
        body = f'<div style="color:#8b949e; font-size:0.88rem; padding:6px 0;">{empty_msg}</div>'
    else:
        bull_html = (
            '<div class="sig-col"><div class="sub-label" style="color:#7ee787; margin-top:0;">🌟 強気サイン達成（GC・W底初突破：'
            + f'{len(bullish)}社）</div>'
            + ("".join(_sig_item_html(x, True) for x in bullish) if bullish else '<div style="color:#8b949e; font-size:0.83rem;">該当なし</div>')
            + "</div>"
        )
        bear_html = (
            '<div class="sig-col"><div class="sub-label" style="color:#ffa198; margin-top:0;">⚠️ 警戒サイン達成（DC・W天井初割れ：'
            + f'{len(bearish)}社）</div>'
            + ("".join(_sig_item_html(x, False) for x in bearish) if bearish else '<div style="color:#8b949e; font-size:0.83rem;">該当なし</div>')
            + "</div>"
        )
        body = f'<div class="sig-grid">{bull_html}{bear_html}</div>'

    count_summary = (
        f"計 {unique_hits}社（強気 {len(bullish)} / 警戒 {len(bearish)}・重複あり）"
        if unique_hits != (len(bullish) + len(bearish))
        else f"計 {unique_hits}社（強気 {len(bullish)} / 警戒 {len(bearish)}）"
    )
    return f"""
    <div class="panel" style="margin-bottom: 20px;">
        <div class="panel-title">
            <span>⚡ 本日の王道サイン達成銘柄（東証プライム等 {checked}/{u_size}社確認・初日達成のみ）</span>
            <span style="font-size:0.78rem; color:#8b949e; font-weight:normal;">{count_summary}</span>
        </div>
        {warn_html}
        {body}
    </div>
    """


def _render_monthly_feedback_section(monthly_feedback):
    """月次フィードバック（1か月後の答え合わせ）HTMLを生成する（月替わり日は自動展開、通常日は折りたたみ）。"""
    if not isinstance(monthly_feedback, dict):
        return ""
    bs = monthly_feedback.get("bullish_summary") or {}
    ss = monthly_feedback.get("bearish_summary") or {}
    is_open = " open" if monthly_feedback.get("is_monthly_report_day") else ""
    total_rec = int(_safe_num(bs.get("total_recorded")) or 0) + int(_safe_num(ss.get("total_recorded")) or 0)
    total_mat = int(_safe_num(bs.get("matured_count")) or 0) + int(_safe_num(ss.get("matured_count")) or 0)
    lb_days = int(_safe_num(monthly_feedback.get("lookback_days")) or 75)
    raw_bps = _safe_num(monthly_feedback.get("cost_bps"))
    cost_pct = (raw_bps if raw_bps is not None else 30.0) / 100.0

    if total_mat == 0:
        inner = (
            f'<div style="color:#8b949e; font-size:0.85rem; margin-top:8px;">'
            f'現在、直近{lb_days}日間の実配信サインを <strong style="color:#e6edf3;">{total_rec}件</strong> 記録中です。'
            f'20営業日（約1か月）経過した分から、毎月初回の営業日に1か月後リターン・日経平均比を自動フィードバックします。</div>'
        )
    else:
        rows = []
        b_cnt = int(_safe_num(bs.get("matured_count")) or 0)
        if b_cnt > 0:
            b_hit = _safe_num(bs.get("hit_rate"))
            b_ret = _safe_num(bs.get("avg_ret_20"))
            b_ex = _safe_num(bs.get("avg_excess_20"))
            b_no = _safe_num(bs.get("avg_next_open_20"))
            ex = f" ／ 日経比 {b_ex:+.2f}%" if b_ex is not None else ""
            no = f"（翌朝始値・往復{cost_pct:.2f}%コスト後 {b_no:+.2f}%）" if b_no is not None else ""
            hit_s = f"{b_hit:.1f}%" if b_hit is not None else "---"
            ret_s = f"{b_ret:+.2f}%" if b_ret is not None else "---"
            rows.append(
                f"<p>🌟 <strong>強気サイン（{b_cnt}件）</strong>："
                f"上昇率 <strong>{hit_s}</strong> ／ 1か月後平均 <strong>{ret_s}</strong>{ex}{no}</p>"
            )
        s_cnt = int(_safe_num(ss.get("matured_count")) or 0)
        if s_cnt > 0:
            s_hit = _safe_num(ss.get("hit_rate"))
            s_ret = _safe_num(ss.get("avg_ret_20"))
            s_ex = _safe_num(ss.get("avg_excess_20"))
            ex = f" ／ 日経比 {s_ex:+.2f}%" if s_ex is not None else ""
            hit_s = f"{s_hit:.1f}%" if s_hit is not None else "---"
            ret_s = f"{s_ret:+.2f}%" if s_ret is not None else "---"
            rows.append(
                f"<p>⚠️ <strong>警戒サイン（{s_cnt}件）</strong>："
                f"下落警戒的中率 <strong>{hit_s}</strong> ／ 1か月後平均 <strong>{ret_s}</strong>{ex}</p>"
            )
        recent = monthly_feedback.get("recent_matured") or []
        if recent:
            li_parts = []
            for r in recent[:6]:
                sp = _safe_num(r.get("sig_price"))
                ep = _safe_num(r.get("exit_price"))
                rv = _safe_num(r.get("ret_20"))
                sp_s = f"{int(round(sp)):,}円" if sp is not None else "---"
                ep_s = f"{int(round(ep)):,}円" if ep is not None else "---"
                if rv is None:
                    r_cls, r_s = "num-even", "---"
                else:
                    r_cls = "num-up" if rv > 0 else ("num-down" if rv < 0 else "num-even")
                    r_s = f"{rv:+.1f}%"
                sig_d = str(r.get("sig_date") or "")
                sig_short = sig_d[5:] if len(sig_d) >= 5 else sig_d
                li_parts.append(
                    f"<li>{_esc(sig_short)} <strong>{_esc(r.get('code', ''))} {_esc(r.get('name', ''))}</strong>"
                    f"（{_esc(' / '.join(r.get('labels') or []))}）：{sp_s} → {ep_s}"
                    f' <strong class="{r_cls}">({r_s})</strong></li>'
                )
            rows.append(f'<ul class="news-list">{"".join(li_parts)}</ul>')
        inner = '<div class="outlook-body" style="margin-top:10px;">' + "".join(rows) + "</div>"

    title_badge = "【今月の月次振り返り】" if monthly_feedback.get("is_monthly_report_day") else "（クリックで展開）"
    return f"""
    <details class="panel" style="margin: 20px 0; border-left: 4px solid #a371f7;"{is_open}>
        <summary style="cursor:pointer; font-weight:700; color:#d2a8ff; font-size:0.96rem; outline:none;">
            📅 月次フィードバック：直近{lb_days}日間の王道サイン1か月後（20営業日後）答え合わせ {title_badge}
        </summary>
        {inner}
    </details>
    """


def generate_cockpit_dashboard(
    market_pulse,
    trusted_feed,
    physical_ai_items,
    watch_items,
    voice_script="",
    data_date=None,
    output_dir="public",
    classic_signals=None,
    monthly_feedback=None,
    voice_audio=None,
):
    """
    コックピット型シンプルダッシュボード（HTML）と履歴JSONを生成・保存する。
    """
    os.makedirs(output_dir, exist_ok=True)
    history_dir = os.path.join(output_dir, "history")
    os.makedirs(history_dir, exist_ok=True)

    now = datetime.now(JST)
    now_str = now.strftime("%Y/%m/%d %H:%M")
    today_str = now.strftime("%Y-%m-%d")
    actual_data_date = data_date or (market_pulse.get("data_date") or today_str)

    report_voice_audio = None
    if isinstance(voice_audio, dict):
        if voice_audio.get("ok") and voice_audio.get("filename"):
            report_voice_audio = {
                "ok": True,
                "filename": voice_audio.get("filename"),
                "mime_type": voice_audio.get("mime_type"),
                "size_bytes": voice_audio.get("size_bytes"),
                "model": voice_audio.get("model"),
                "voice": voice_audio.get("voice"),
                "data_date": voice_audio.get("data_date"),
                "cache_key": voice_audio.get("cache_key"),
            }
        else:
            report_voice_audio = {"ok": False}

    # 履歴JSON（既存キー data_date / watch_data を維持しつつ v4 データを保存）
    report_dict = {
        "mode": "cockpit_v4",
        "updated_at": now_str,
        "date": today_str,
        "data_date": actual_data_date,
        "market_pulse": market_pulse,
        "trusted_feed": trusted_feed,
        "classic_signals": classic_signals,
        "monthly_feedback": monthly_feedback,
        "physical_ai_data": physical_ai_items,
        "watch_data": watch_items,
        "voice_script": voice_script,
        "voice_audio": report_voice_audio,
    }
    with open(os.path.join(output_dir, "report.json"), "w", encoding="utf-8") as f:
        json.dump(report_dict, f, ensure_ascii=False, indent=2)
    with open(os.path.join(history_dir, f"{actual_data_date}.json"), "w", encoding="utf-8") as f:
        json.dump(report_dict, f, ensure_ascii=False, indent=2)

    jp_fg = market_pulse.get("japan_fear_greed") or {}
    us_fg = market_pulse.get("fear_greed") or {}
    nk = market_pulse.get("nikkei") or {}
    gl = market_pulse.get("global") or {}
    sr = market_pulse.get("sector_rotation") or {}
    m_news = market_pulse.get("macro_news") or []
    is_caution = (market_pulse.get("risk_gate_mode") == "CAUTION_OBSERVE_ONLY") or (nk.get("is_above_ma200") is False)

    main_fg = jp_fg if jp_fg else us_fg
    jp_fg_svg = _build_fear_greed_svg(main_fg.get("score", 50), main_fg.get("label_ja", "中立"), main_fg.get("color", "#ffd54f"))
    us_score = max(0.0, min(100.0, float(us_fg.get("score", 50) or 50)))
    us_fg_bar_html = f"""
    <div style="margin-top:12px; padding:10px 12px; background:#0d1117; border:1px solid #262c36; border-radius:8px;">
        <div style="display:flex; justify-content:space-between; align-items:baseline; font-size:0.84rem; margin-bottom:5px;">
            <span>🇺🇸 <strong>米国 CNN Fear &amp; Greed</strong></span>
            <span><strong style="font-size:1.05rem; color:{_esc(us_fg.get('color', '#ffd54f'))};">{us_score:.1f}</strong> <span style="color:{_esc(us_fg.get('color', '#ffd54f'))}; font-weight:700;">({_esc(us_fg.get('label_ja', '中立'))})</span></span>
        </div>
        <div style="position:relative; height:10px; border-radius:5px; background:linear-gradient(90deg, #ef5350 0%, #ff8a65 30%, #ffd54f 50%, #81c784 72%, #26a69a 100%);">
            <div style="position:absolute; left:calc({us_score:.1f}% - 5px); top:-3px; width:10px; height:16px; background:#ffffff; border:2px solid #0d1117; border-radius:3px;"></div>
        </div>
        <div style="font-size:0.74rem; color:#8b949e; margin-top:5px;">{_esc(us_fg.get('basis', ''))}</div>
    </div>
    """

    caution_banner = ""
    if is_caution:
        caution_banner = """
        <div class="caution-banner">
            ⚠️ <strong>地合い警戒（日経平均 200日線割れ）</strong>：長期トレンド下向きの警戒局面です。無理な新規買いは控え、市場温度計と底打ちサイン（ダブルボトム等）の確認を優先してください。
        </div>
        """

    # 主要指数・先行指標（NVDA/TSLA）ミニテーブル
    def _idx_row(label, item_dict, suffix=""):
        if not item_dict or not item_dict.get("ok"):
            return f'<div class="idx-row"><span class="idx-name">{_esc(label)}</span><span class="num-even">取得待機</span></div>'
        p = item_dict["price"]
        dp = item_dict.get("diff_pct", 0.0)
        cls = "num-up" if dp > 0 else ("num-down" if dp < 0 else "num-even")
        p_fmt = f"{p:,.2f}{suffix}" if isinstance(p, float) and p < 10000 else f"{p:,.0f}{suffix}"
        return f'<div class="idx-row"><span class="idx-name">{_esc(label)}</span><span><strong>{p_fmt}</strong> <span class="{cls}">({dp:+.1f}%)</span></span></div>'

    nk_cls = "num-up" if nk.get("diff", 0) > 0 else ("num-down" if nk.get("diff", 0) < 0 else "num-even")
    nk_sign = "+" if nk.get("diff", 0) > 0 else ""

    def _leader_box(label, d):
        if not d or not d.get("ok"):
            return f'<div class="leader-box"><strong>{_esc(label)}</strong>：<span style="color:#8b949e;">次回オンライン実行時に更新</span></div>'
        dp = d.get("diff_pct", 0.0)
        cls = "num-up" if dp > 0 else ("num-down" if dp < 0 else "num-even")
        hl = f'<div class="leader-hl">📰 {_esc(d["headline"])}</div>' if d.get("headline") else ""
        return f"""
        <div class="leader-box">
            <div style="display:flex; justify-content:space-between; align-items:baseline; gap:8px;">
                <strong>{_esc(label)}</strong>
                <span><strong>${d['price']:,.2f}</strong> <span class="{cls}">({dp:+.1f}%)</span></span>
            </div>
            <div class="leader-note">{_esc(d.get('movement_note', ''))}</div>
            {hl}
        </div>
        """

    outlook_lines = "".join(
        f"<p>{_esc(ln)}</p>" for ln in (market_pulse.get("outlook_text") or "").splitlines() if ln.strip()
    )
    macro_news_html = ""
    if m_news:
        macro_news_html = (
            '<div class="macro-news-wrap"><div class="sub-label">📰 最新マクロ見出し</div><ul class="news-list">'
            + "".join(
                f'<li><a href="{_safe_href(n.get("link"))}" target="_blank" rel="noopener noreferrer">{_esc(n.get("title", ""))}</a></li>'
                for n in m_news[:4]
            )
            + "</ul></div>"
        )

    # 信頼できる発信者パネル
    curator_cards = []
    for c in ((trusted_feed or {}).get("curators") or []):
        items_html = ""
        if c.get("items"):
            items_html = "<ul class='news-list'>" + "".join(
                f'<li><a href="{_safe_href(it.get("link"))}" target="_blank" rel="noopener noreferrer">{_esc(it.get("title", ""))}</a>'
                f' <span class="pub-tag">{_esc(it.get("source_label", ""))} {_esc(it.get("published", ""))}</span></li>'
                for it in c["items"]
            ) + "</ul>"
        else:
            items_html = '<div style="color:#8b949e; font-size:0.84rem; margin-top:6px;">新着トピック取得待機中</div>'
        curator_cards.append(f"""
        <div class="curator-card">
            <div class="curator-name">{_esc(c.get('name', ''))}</div>
            <div class="curator-role">{_esc(c.get('role', ''))}</div>
            {items_html}
        </div>
        """)

    trend_summary_html = "".join(
        f"<p>{_esc(ln)}</p>" for ln in ((trusted_feed or {}).get("trend_summary") or "").splitlines() if ln.strip()
    )

    pai_cards_html = "".join(_render_stock_card(it, "pai", is_physical_ai=True) for it in (physical_ai_items or []))
    watch_cards_html = "".join(_render_stock_card(it, "watch", is_physical_ai=False) for it in (watch_items or []))
    classic_signals_html = _render_classic_signals_section(classic_signals)
    monthly_fb_html = _render_monthly_feedback_section(monthly_feedback)
    monthly_fb_top_html = monthly_fb_html if (isinstance(monthly_feedback, dict) and monthly_feedback.get("is_monthly_report_day")) else ""
    monthly_fb_bottom_html = "" if monthly_fb_top_html else monthly_fb_html

    def _sanitize_json_val(v):
        if isinstance(v, float):
            return v if math.isfinite(v) else None
        if isinstance(v, dict):
            return {k: _sanitize_json_val(val) for k, val in v.items()}
        if isinstance(v, list):
            return [_sanitize_json_val(x) for x in v]
        return v

    # Script 内 JSON は </script>, <!--, \u2028, \u2029, NaN による構文破壊を完全防御
    def _safe_json(obj):
        clean = _sanitize_json_val(obj)
        s = json.dumps(clean, ensure_ascii=False, allow_nan=False)
        return (
            s.replace("</", "<\\/")
            .replace("<!--", "<\\!--")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
        )

    sectors_json = _safe_json(sr.get("sectors") or [])
    pai_json = _safe_json(physical_ai_items or [])
    watch_json = _safe_json(watch_items or [])
    voice_json = _safe_json(voice_script or "")
    has_gemini_audio = bool(isinstance(voice_audio, dict) and voice_audio.get("ok") and voice_audio.get("filename"))
    voice_audio_json = _safe_json(voice_audio if has_gemini_audio else None)
    if has_gemini_audio:
        va_file = _esc(voice_audio.get("filename"))
        va_ck = _esc(voice_audio.get("cache_key") or actual_data_date)
        va_voice = _esc(voice_audio.get("voice") or "Sulafat")
        va_model = _esc(voice_audio.get("model") or "gemini-3.8-flash-tts")
        va_kb = (voice_audio.get("size_bytes") or 0) / 1024.0
        va_size_txt = f" ・ {va_kb:.0f} KB" if va_kb > 0 else ""
        voice_bar_html = f"""
            <div class="voice-bar">
                <div style="display:flex; justify-content:space-between; align-items:center; gap:6px; flex-wrap:wrap;">
                    <span style="font-size:0.84rem; font-weight:700; color:#7ee787;">🎙️ Gemini 音声ブリーフィング（{va_voice}・AI自然音声）</span>
                    <button class="btn" style="padding:2px 8px; font-size:0.72rem;" onclick="playBrowserSpeechFallback()">ブラウザ音声で聴く</button>
                </div>
                <audio id="briefingAudio" controls preload="metadata" src="{va_file}?v={va_ck}" style="width:100%; height:36px; margin-top:6px;"></audio>
                <div class="voice-controls">
                    <button class="btn btn-voice" id="btnVoicePlay" onclick="playVoiceBriefing()">▶ 音声で聴く</button>
                    <button class="btn" onclick="pauseResumeVoice()">⏸ 一時停止</button>
                    <button class="btn" onclick="stopVoiceBriefing()">⏹ 停止</button>
                    <select id="voiceRate" class="voice-select" title="再生速度" onchange="applyVoiceRate()">
                        <option value="0.9">0.9x</option>
                        <option value="1.0" selected>1.0x 標準</option>
                        <option value="1.15">1.15x やや速め</option>
                        <option value="1.3">1.3x 速め</option>
                    </select>
                </div>
                <div id="voiceStatus" style="font-size:0.75rem; color:#8b949e; margin-top:4px;">{va_model} で生成した自然音声です（PC・スマホ共通{va_size_txt}）</div>
            </div>"""
    else:
        voice_bar_html = """
            <div class="voice-bar">
                <div style="font-size:0.84rem; font-weight:700; color:#7ee787;">🔊 音声ブリーフィング（ブラウザ無料読み上げ）</div>
                <div class="voice-controls">
                    <button class="btn btn-voice" id="btnVoicePlay" onclick="playVoiceBriefing()">▶ 音声で聴く</button>
                    <button class="btn" onclick="pauseResumeVoice()">⏸ 一時停止</button>
                    <button class="btn" onclick="stopVoiceBriefing()">⏹ 停止</button>
                    <select id="voiceRate" class="voice-select" title="読み上げ速度" onchange="applyVoiceRate()">
                        <option value="0.9">0.9x</option>
                        <option value="1.0" selected>1.0x 標準</option>
                        <option value="1.15">1.15x やや速め</option>
                        <option value="1.3">1.3x 速め</option>
                    </select>
                    <select id="voiceSelect" class="voice-select" title="日本語音声選択"></select>
                </div>
                <div id="voiceStatus" style="font-size:0.75rem; color:#8b949e; margin-top:4px;">Edgeの日本語音声（Nanami等）で本日の相場を要約再生します</div>
            </div>"""

    html_doc = f"""<!DOCTYPE html>
<html lang="ja">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Market Cockpit v4｜市場温度計＆フィジカルAI</title>
    <script src="https://unpkg.com/lightweight-charts@4.1.1/dist/lightweight-charts.standalone.production.js"></script>
    <style>
        :root {{
            --bg: #0d1117;
            --panel: #161b22;
            --panel-alt: #1c222b;
            --border: #30363d;
            --text: #e6edf3;
            --muted: #8b949e;
            --up: #69f0ae;
            --down: #ff6b6b;
            --accent: #58a6ff;
            --gold: #ffd54f;
        }}
        * {{ box-sizing: border-box; }}
        body {{
            margin: 0; padding: 18px; background: var(--bg); color: var(--text);
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Hiragino Kaku Gothic ProN", Meiryo, sans-serif;
            line-height: 1.55; overflow-x: hidden;
        }}
        .container {{ max-width: 1440px; width: 100%; margin: 0 auto; }}
        .topbar {{
            display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px;
            border-bottom: 1px solid var(--border); padding-bottom: 12px; margin-bottom: 16px;
        }}
        .topbar h1 {{ margin: 0; font-size: 1.35rem; letter-spacing: 0.02em; }}
        .topbar-meta {{ display: flex; align-items: center; gap: 10px; flex-wrap: wrap; font-size: 0.85rem; color: var(--muted); }}
        .btn {{
            background: #21262d; color: var(--text); border: 1px solid var(--border);
            padding: 6px 12px; border-radius: 6px; font-size: 0.84rem; font-weight: 600; cursor: pointer;
        }}
        .btn:hover {{ background: #30363d; }}
        .btn-primary {{ background: #1f6feb; border-color: #388bfd; color: #fff; }}
        .btn-primary:hover {{ background: #388bfd; }}
        .btn-voice {{ background: linear-gradient(135deg, #238636, #2ea043); border-color: #3fb950; color: #fff; }}
        .btn-voice:hover {{ filter: brightness(1.08); }}
        .caution-banner {{
            background: linear-gradient(145deg, #321316, #1c1113); border: 2px solid #f85149;
            color: #ffdcd7; padding: 12px 16px; border-radius: 8px; margin-bottom: 16px; font-size: 0.92rem;
        }}
        .cockpit-grid {{
            display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 16px; margin-bottom: 18px;
        }}
        .panel {{
            background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 16px;
            min-width: 0; overflow: hidden;
        }}
        .panel-title {{
            font-size: 0.98rem; font-weight: 700; color: var(--accent); margin: 0 0 12px 0;
            display: flex; justify-content: space-between; align-items: center; gap: 8px;
        }}
        .sub-note {{ font-size: 0.78rem; color: var(--muted); text-align: center; margin-top: 4px; }}
        .tab-group {{ display: flex; gap: 4px; }}
        .tab-btn {{
            background: #21262d; color: var(--muted); border: 1px solid var(--border);
            padding: 3px 9px; border-radius: 4px; font-size: 0.76rem; cursor: pointer; font-weight: 600;
        }}
        .tab-btn.active {{ background: #1f6feb; color: #fff; border-color: #388bfd; }}
        .sector-row {{ margin-bottom: 11px; }}
        .sector-top {{ display: flex; justify-content: space-between; font-size: 0.85rem; margin-bottom: 4px; }}
        .bar-track {{
            position: relative; height: 14px; background: #0d1117; border-radius: 7px;
            border: 1px solid #262c36; overflow: hidden;
        }}
        .bar-zero {{ position: absolute; left: 50%; top: 0; bottom: 0; width: 1px; background: #484f58; }}
        .bar-fill {{ position: absolute; top: 1px; bottom: 1px; border-radius: 4px; transition: all 0.25s; }}
        .sector-summary {{
            margin-top: 10px; padding: 8px 10px; background: #0d1117; border-left: 3px solid var(--accent);
            border-radius: 4px; font-size: 0.82rem; color: #c9d1d9;
        }}
        .nk-hero {{
            background: #0d1117; border: 1px solid #262c36; border-radius: 8px; padding: 10px 12px; margin-bottom: 10px;
        }}
        .nk-price {{ font-size: 1.45rem; font-weight: 800; color: #fff; }}
        .idx-row {{
            display: flex; justify-content: space-between; padding: 4px 0; border-bottom: 1px solid rgba(255,255,255,0.05);
            font-size: 0.86rem;
        }}
        .idx-name {{ color: var(--muted); }}
        .leader-grid {{ display: grid; grid-template-columns: minmax(0, 1fr); gap: 8px; margin-top: 10px; }}
        .leader-box {{ background: #0d1117; border: 1px solid #262c36; border-radius: 6px; padding: 8px 10px; font-size: 0.84rem; min-width: 0; overflow: hidden; }}
        .leader-note {{ font-size: 0.76rem; color: #9ecbff; margin-top: 2px; }}
        .leader-hl {{ font-size: 0.74rem; color: var(--muted); margin-top: 3px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 100%; }}
        .voice-bar {{
            margin-top: 12px; padding: 10px; background: linear-gradient(145deg, #13221a, #0d1512);
            border: 1px solid #2ea043; border-radius: 8px;
        }}
        .voice-controls {{ display: flex; flex-wrap: wrap; gap: 6px; align-items: center; margin-top: 6px; }}
        .voice-select {{
            background: #0d1117; color: var(--text); border: 1px solid var(--border);
            border-radius: 5px; padding: 4px 6px; font-size: 0.78rem; max-width: 170px;
        }}
        .two-col {{ display: grid; grid-template-columns: minmax(0, 1.1fr) minmax(0, 1.4fr); gap: 16px; margin-bottom: 20px; }}
        .outlook-body p {{ margin: 0 0 8px 0; font-size: 0.9rem; color: #d0d7de; }}
        .sub-label {{ font-size: 0.8rem; font-weight: 700; color: var(--muted); margin: 10px 0 4px 0; }}
        .curator-grid {{ display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin-top: 10px; }}
        .curator-card {{ background: #0d1117; border: 1px solid #262c36; border-radius: 8px; padding: 10px 12px; min-width: 0; overflow: hidden; }}
        .sig-grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }}
        .sig-col {{ display: flex; flex-direction: column; gap: 10px; min-width: 0; }}
        .sig-card {{ background: #0d1117; border: 1px solid #262c36; border-radius: 8px; padding: 10px 12px; min-width: 0; overflow: hidden; }}
        .curator-name {{ font-weight: 700; color: #fff; font-size: 0.9rem; }}
        .curator-role {{ font-size: 0.75rem; color: var(--muted); margin-bottom: 6px; }}
        .section-heading {{
            font-size: 1.12rem; margin: 22px 0 12px 0; padding-left: 10px;
            border-left: 4px solid var(--accent); color: #fff; display: flex; align-items: center; gap: 8px;
        }}
        .section-heading.theme {{ border-left-color: #ffd54f; color: #ffe082; }}
        .stocks-grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }}
        .stock-card {{
            background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 14px;
            min-width: 0; overflow: hidden;
        }}
        .stock-head {{ display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap; gap: 8px; }}
        .stock-code {{ color: var(--accent); font-weight: 700; font-size: 0.92rem; margin-right: 4px; }}
        .stock-name {{ font-size: 1.05rem; color: #fff; }}
        .stock-price {{ font-size: 1.12rem; font-weight: 800; color: #fff; margin-right: 6px; }}
        .num-up {{ color: var(--up); font-weight: 700; }}
        .num-down {{ color: var(--down); font-weight: 700; }}
        .num-even {{ color: var(--muted); font-weight: 700; }}
        .badge-row {{ display: flex; flex-wrap: wrap; gap: 5px; margin: 8px 0; }}
        .badge {{ font-size: 0.76rem; font-weight: 700; padding: 3px 8px; border-radius: 4px; display: inline-block; }}
        .b-up {{ background: rgba(46,160,67,0.2); color: #7ee787; border: 1px solid #2ea043; }}
        .b-down {{ background: rgba(248,81,73,0.18); color: #ffa198; border: 1px solid #f85149; }}
        .b-gc {{ background: rgba(255,213,79,0.2); color: #ffe082; border: 1px solid #d29922; }}
        .b-dc {{ background: rgba(248,81,73,0.2); color: #ff9e9e; border: 1px solid #f85149; }}
        .b-warn {{ background: rgba(210,153,34,0.22); color: #ffd54f; border: 1px solid #d29922; }}
        .b-theme {{ background: rgba(88,166,255,0.16); color: #79c0ff; border: 1px solid #388bfd; margin-left: 6px; }}
        .b-muted {{ background: rgba(139,148,158,0.14); color: #c9d1d9; border: 1px solid #30363d; }}
        .fund-row {{
            display: flex; flex-wrap: wrap; align-items: center; gap: 10px;
            margin: 6px 0 8px 0; padding: 6px 10px; background: #0d1117;
            border: 1px solid #262c36; border-radius: 6px; font-size: 0.8rem; color: #e6edf3;
        }}
        .f-lbl {{ color: var(--muted); font-size: 0.74rem; margin-right: 2px; }}
        .stock-comment {{
            background: #0d1117; border-left: 3px solid #8957e5; border-radius: 4px;
            padding: 8px 10px; font-size: 0.85rem; color: #d0d7de; margin: 8px 0;
        }}
        .chart-wrap {{ position: relative; margin-top: 8px; }}
        .chart-legend {{
            position: absolute; top: 6px; left: 8px; z-index: 10; font-size: 0.74rem;
            padding: 3px 7px; background: rgba(13,17,23,0.82); border: 1px solid #30363d;
            border-radius: 4px; display: flex; flex-wrap: wrap; gap: 8px;
        }}
        .chart-canvas {{ width: 100%; height: 225px; border: 1px solid #262c36; border-radius: 6px; overflow: hidden; }}
        .news-list {{ margin: 8px 0 0 0; padding-left: 16px; font-size: 0.8rem; color: var(--muted); }}
        .news-list li {{ margin-bottom: 4px; }}
        .news-list a {{ color: #9ecbff; text-decoration: none; }}
        .news-list a:hover {{ text-decoration: underline; }}
        .pub-tag {{ font-size: 0.72rem; color: #6e7681; margin-left: 4px; }}
        .card-links {{ margin-top: 10px; display: flex; flex-wrap: wrap; gap: 6px; font-size: 0.76rem; }}
        .card-links a {{
            color: #9ecbff; text-decoration: none; background: #0d1117;
            border: 1px solid #30363d; border-radius: 5px; padding: 4px 8px; font-weight: 600;
        }}
        .card-links a:hover {{ background: #21262d; color: #fff; border-color: #58a6ff; }}
        .footer-note {{
            margin-top: 28px; padding: 14px; background: var(--panel); border: 1px solid var(--border);
            border-radius: 8px; font-size: 0.82rem; color: var(--muted);
        }}
        @media (max-width: 1080px) {{
            .cockpit-grid, .two-col, .curator-grid, .sig-grid, .stocks-grid {{ grid-template-columns: 1fr; }}
        }}
    </style>
</head>
<body>
<div class="container">
    <div class="topbar">
        <h1>🛰️ Market Cockpit v4 <span style="font-size:0.85rem; font-weight:normal; color:#8b949e;">｜市場温度計・セクター4分野・フィジカルAI</span></h1>
        <div class="topbar-meta">
            <span>基準日: <strong style="color:#fff;">{_esc(actual_data_date)}</strong></span>
            <span>更新: {_esc(now_str)}</span>
            <button class="btn" onclick="location.reload()">🔄 最新表示</button>
            <label style="display:inline-flex; align-items:center; gap:4px; cursor:pointer;">
                <input type="checkbox" id="autoReloadChk" onchange="toggleAutoReload(this.checked)"> 常時表示(30分毎更新)
            </label>
        </div>
    </div>

    {caution_banner}

    <!-- 上部コックピット 3連パネル -->
    <div class="cockpit-grid">
        <!-- 1. 日米 Fear & Greed 市場温度計（日本株メイン＋米国CNN併記） -->
        <div class="panel">
            <div class="panel-title"><span>🌡️ 🇯🇵日本株 ＆ 🇺🇸米国 市場温度計</span></div>
            <div style="text-align:center; font-size:0.82rem; font-weight:700; color:#e6edf3; margin-bottom:2px;">🇯🇵 日本株 市場温度計（独自合成）</div>
            {jp_fg_svg}
            <div class="sub-note">{_esc(main_fg.get('basis', ''))}</div>
            {us_fg_bar_html}
        </div>

        <!-- 2. セクターローテーション 4分野グラフ -->
        <div class="panel">
            <div class="panel-title">
                <span>🔄 セクターローテーション 4分野</span>
                <div class="tab-group">
                    <button class="tab-btn" id="tab-5d" onclick="renderSectorBars('ret_5d')">1週</button>
                    <button class="tab-btn active" id="tab-20d" onclick="renderSectorBars('ret_20d')">1か月</button>
                    <button class="tab-btn" id="tab-60d" onclick="renderSectorBars('ret_60d')">3か月</button>
                </div>
            </div>
            <div id="sectorBarsContainer"></div>
            <div class="sector-summary">{_esc(sr.get('flow_summary', ''))}</div>
        </div>

        <!-- 3. 主要指数・NVDA/TSLA先行指標 ＆ 音声ブリーフィング -->
        <div class="panel">
            <div class="panel-title"><span>🇺🇸 主要指数 ＆ フィジカルAI先行指標</span></div>
            <div class="nk-hero">
                <div style="font-size:0.78rem; color:#8b949e;">日経平均株価 ｜ {_esc(nk.get('status_text', ''))}</div>
                <div>
                    <span class="nk-price">{nk.get('close', 0):,}円</span>
                    <span class="{nk_cls}" style="margin-left:8px;">{nk_sign}{nk.get('diff', 0):,}円 ({nk.get('diff_pct', 0.0):+.2f}%)</span>
                </div>
            </div>
            {_idx_row('S&P500', gl.get('sp500'), '')}
            {_idx_row('VIX 恐怖指数', gl.get('vix'), '')}
            {_idx_row('ドル円', gl.get('usdjpy'), '円')}
            <div class="leader-grid">
                {_leader_box('🇺🇸 NVIDIA (NVDA) — AI基盤先行指標', gl.get('nvda'))}
                {_leader_box('🇺🇸 Tesla (TSLA) — 自動運転・人型ロボット', gl.get('tsla'))}
            </div>
            {voice_bar_html}
        </div>
    </div>

    <!-- 情勢見通し ＆ 信頼できる発信者 -->
    <div class="two-col">
        <div class="panel">
            <div class="panel-title"><span>🌍 最近の情勢と見通し</span></div>
            <div class="outlook-body">{outlook_lines}</div>
            {macro_news_html}
        </div>
        <div class="panel">
            <div class="panel-title"><span>🧠 信頼できる発信者 ＆ フィジカルAIトレンド</span></div>
            <div class="outlook-body" style="background:#0d1117; padding:10px 12px; border-radius:6px; border-left:3px solid #ffd54f;">
                {trend_summary_html}
            </div>
            <div class="curator-grid">
                {''.join(curator_cards)}
            </div>
        </div>
    </div>

    {monthly_fb_top_html}

    <!-- 本日の王道サイン達成銘柄（東証プライム100社） -->
    {classic_signals_html}

    <!-- フィジカルAI 注目企業（6社） -->
    <h2 class="section-heading theme">🤖 フィジカルAI 注目企業モニター（{len(physical_ai_items or [])}社）</h2>
    <div class="stocks-grid">
        {pai_cards_html}
    </div>

    <!-- マイ監視銘柄（9社） -->
    <h2 class="section-heading">📋 マイ監視銘柄（{len(watch_items or [])}社・王道チャート4サイン）</h2>
    <div class="stocks-grid">
        {watch_cards_html}
    </div>

    {monthly_fb_bottom_html}

    <div class="footer-note">
        <strong>💡 王道チャート4サインの見方：</strong>
        ① <strong>200日移動平均線</strong>（長期上昇帯か調整帯かの大局） ／
        ② <strong>ゴールデンクロス・デッドクロス</strong>（中期25×75日・長期50×200日のトレンド転換） ／
        ③ <strong>ダブルトップ</strong>（高値圏での天井警戒） ／
        ④ <strong>ダブルボトム</strong>（安値圏での底打ち反発確認）。
        ※本画面は判断支援用の整理ツールであり、最終判断はご自身の責任で行ってください。
    </div>
</div>

<script>
    const SECTOR_DATA = {sectors_json};
    const PHYSICAL_AI_DATA = {pai_json};
    const WATCH_DATA = {watch_json};
    const VOICE_SCRIPT = {voice_json};
    const VOICE_AUDIO_META = {voice_audio_json};

    function escHtml(val) {{
        return String(val == null ? '' : val)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }}

    function safeCssColor(col) {{
        const c = String(col || '');
        return /^#[0-9a-fA-F]{{3,8}}$/.test(c) ? c : '#58a6ff';
    }}

    // 1. セクターローテーション 4分野 横棒グラフ描画
    function renderSectorBars(fieldKey) {{
        ['ret_5d', 'ret_20d', 'ret_60d'].forEach(k => {{
            const b = document.getElementById('tab-' + k.replace('ret_', ''));
            if (b) b.classList.toggle('active', k === fieldKey);
        }});
        const box = document.getElementById('sectorBarsContainer');
        if (!box) return;
        if (!Array.isArray(SECTOR_DATA) || SECTOR_DATA.length === 0) {{
            box.innerHTML = '<div style="color:#8b949e; font-size:0.84rem; padding:12px 0;">セクターデータ集計待ち</div>';
            return;
        }}
        const numVal = (s) => {{
            const n = Number(s && s[fieldKey]);
            return Number.isFinite(n) ? n : 0;
        }};
        const vals = SECTOR_DATA.map(s => Math.abs(numVal(s)));
        const maxAbs = Math.max(5, ...vals);
        const sorted = [...SECTOR_DATA].sort((a, b) => numVal(b) - numVal(a));
        box.innerHTML = sorted.map(s => {{
            const v = numVal(s);
            const pctWidth = Math.min(48, (Math.abs(v) / maxAbs) * 48);
            const leftPct = v >= 0 ? 50 : (50 - pctWidth);
            const barColor = v >= 0 ? safeCssColor(s.color) : '#ff6b6b';
            const txtCls = v >= 0 ? 'num-up' : 'num-down';
            const sign = v > 0 ? '+' : '';
            return `
                <div class="sector-row">
                    <div class="sector-top">
                        <span>${{escHtml(s.icon)}} <strong>${{escHtml(s.name)}}</strong> <span style="color:#8b949e; font-size:0.74rem;">(200日線上 ${{escHtml(s.above_ma200_ratio_text)}})</span></span>
                        <span class="${{txtCls}}">${{sign}}${{v.toFixed(1)}}%</span>
                    </div>
                    <div class="bar-track">
                        <div class="bar-zero"></div>
                        <div class="bar-fill" style="left:${{leftPct.toFixed(1)}}%; width:${{pctWidth.toFixed(1)}}%; background:${{barColor}};"></div>
                    </div>
                </div>
            `;
        }}).join('');
    }}

    // 2. シンプル王道チャート（ローソク足 + MA25/50/75/200 + ダブルトップ/ボトムのネックライン）
    function renderSimpleChart(item, prefix) {{
        try {{
            if (!item || item.error || !Array.isArray(item.history_data) || item.history_data.length === 0) return;
            const cid = 'chart-' + prefix + '-' + item.code;
            const container = document.getElementById(cid);
            if (!container || typeof LightweightCharts === 'undefined') return;

            const cData = [], vData = [], m25 = [], m50 = [], m75 = [], m200 = [];
            let l25 = '-', l50 = '-', l75 = '-', l200 = '-';
            let lastTime = '';
            item.history_data.forEach(d => {{
                if (
                    d && d.time && d.time !== lastTime &&
                    typeof d.open === 'number' && Number.isFinite(d.open) &&
                    typeof d.high === 'number' && Number.isFinite(d.high) &&
                    typeof d.low === 'number' && Number.isFinite(d.low) &&
                    typeof d.close === 'number' && Number.isFinite(d.close)
                ) {{
                    cData.push({{ time: d.time, open: d.open, high: d.high, low: d.low, close: d.close }});
                    const volVal = (typeof d.volume === 'number' && Number.isFinite(d.volume)) ? d.volume : 0;
                    vData.push({{ time: d.time, value: volVal, color: d.close >= d.open ? 'rgba(255,107,107,0.45)' : 'rgba(38,166,154,0.45)' }});
                    if (typeof d.ma25 === 'number' && Number.isFinite(d.ma25)) {{ m25.push({{ time: d.time, value: d.ma25 }}); l25 = Math.round(d.ma25).toLocaleString(); }}
                    if (typeof d.ma50 === 'number' && Number.isFinite(d.ma50)) {{ m50.push({{ time: d.time, value: d.ma50 }}); l50 = Math.round(d.ma50).toLocaleString(); }}
                    if (typeof d.ma75 === 'number' && Number.isFinite(d.ma75)) {{ m75.push({{ time: d.time, value: d.ma75 }}); l75 = Math.round(d.ma75).toLocaleString(); }}
                    if (typeof d.ma200 === 'number' && Number.isFinite(d.ma200)) {{ m200.push({{ time: d.time, value: d.ma200 }}); l200 = Math.round(d.ma200).toLocaleString(); }}
                    lastTime = d.time;
                }}
            }});
            if (cData.length === 0) return;

            const chart = LightweightCharts.createChart(container, {{
                autoSize: true,
                layout: {{ background: {{ type: 'solid', color: '#0d1117' }}, textColor: '#c9d1d9' }},
                grid: {{ vertLines: {{ color: '#1f2630' }}, horzLines: {{ color: '#1f2630' }} }},
                rightPriceScale: {{ borderColor: '#30363d', scaleMargins: {{ top: 0.14, bottom: 0.22 }} }},
                timeScale: {{ borderColor: '#30363d', timeVisible: false }},
                handleScroll: false,
                handleScale: false,
            }});

            const candles = chart.addCandlestickSeries({{
                upColor: '#ff6b6b', downColor: '#26a69a', borderVisible: false,
                wickUpColor: '#ff6b6b', wickDownColor: '#26a69a',
            }});
            const ma25s = chart.addLineSeries({{ color: '#58a6ff', lineWidth: 1, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false }});
            const ma50s = chart.addLineSeries({{ color: '#a371f7', lineWidth: 1, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false }});
            const ma75s = chart.addLineSeries({{ color: '#ff6b6b', lineWidth: 1, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false }});
            const ma200s = chart.addLineSeries({{ color: '#ffa657', lineWidth: 2, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false }});
            const vols = chart.addHistogramSeries({{
                color: '#26a69a', lastValueVisible: false, priceLineVisible: false, priceScaleId: 'vol',
            }});
            chart.priceScale('vol').applyOptions({{ scaleMargins: {{ top: 0.82, bottom: 0 }} }});

            candles.setData(cData);
            vols.setData(vData);
            ma25s.setData(m25);
            ma50s.setData(m50);
            ma75s.setData(m75);
            ma200s.setData(m200);

            if (item.double_top && typeof item.double_top.neckline === 'number' && Number.isFinite(item.double_top.neckline)) {{
                candles.createPriceLine({{
                    price: item.double_top.neckline, color: '#ff6b6b', lineWidth: 1,
                    lineStyle: LightweightCharts.LineStyle.Dashed, axisLabelVisible: true, title: 'W天井ネック',
                }});
            }}
            if (item.double_bottom && typeof item.double_bottom.neckline === 'number' && Number.isFinite(item.double_bottom.neckline)) {{
                candles.createPriceLine({{
                    price: item.double_bottom.neckline, color: '#69f0ae', lineWidth: 1,
                    lineStyle: LightweightCharts.LineStyle.Dashed, axisLabelVisible: true, title: 'W底ネック',
                }});
            }}

            chart.timeScale().fitContent();
            const lg = document.getElementById('legend-' + prefix + '-' + item.code);
            if (lg) {{
                lg.innerHTML =
                    `<span style="color:#58a6ff;">■25日:${{l25}}</span>` +
                    `<span style="color:#a371f7;">■50日:${{l50}}</span>` +
                    `<span style="color:#ff6b6b;">■75日:${{l75}}</span>` +
                    `<span style="color:#ffa657;font-weight:bold;">■200日:${{l200}}</span>`;
            }}
        }} catch (err) {{
            console.error('Chart render error:', item && item.code, err);
        }}
    }}

    // 3. Gemini 3.8 TTS 自然音声プレイヤー（読み込み失敗時は Web Speech API へ自動フォールバック）
    let jpVoices = [];
    let activeAudioMode = 'idle'; // 'audio' | 'speech' | 'idle'

    function getBriefingAudioEl() {{
        return document.getElementById('briefingAudio');
    }}

    function getSelectedRate() {{
        const rateEl = document.getElementById('voiceRate');
        const r = rateEl ? Number(rateEl.value || 1.0) : 1.0;
        return Number.isFinite(r) && r > 0 ? r : 1.0;
    }}

    function applyVoiceRate() {{
        const a = getBriefingAudioEl();
        if (a) {{
            try {{ a.playbackRate = getSelectedRate(); }} catch (e) {{}}
        }}
    }}

    function loadJapaneseVoices() {{
        const sel = document.getElementById('voiceSelect');
        if (!sel || typeof window === 'undefined' || !('speechSynthesis' in window)) return;
        const all = window.speechSynthesis.getVoices() || [];
        jpVoices = all.filter(v => (v.lang || '').toLowerCase().startsWith('ja'));
        jpVoices.sort((a, b) => {{
            const score = (v) => {{
                const n = v.name || '';
                if (n.includes('Nanami') || n.includes('Keita')) return 3;
                if (n.includes('Natural') || n.includes('Google')) return 2;
                return 1;
            }};
            return score(b) - score(a);
        }});
        sel.innerHTML = '';
        if (jpVoices.length === 0) {{
            const opt = document.createElement('option');
            opt.value = '';
            opt.textContent = '標準日本語音声';
            sel.appendChild(opt);
            return;
        }}
        jpVoices.forEach((v, idx) => {{
            const opt = document.createElement('option');
            opt.value = String(idx);
            opt.textContent = v.name;
            sel.appendChild(opt);
        }});
    }}

    function playBrowserSpeechFallback() {{
        const st = document.getElementById('voiceStatus');
        const a = getBriefingAudioEl();
        if (a) {{
            try {{ a.pause(); a.currentTime = 0; }} catch (e) {{}}
        }}
        if (typeof window === 'undefined' || !('speechSynthesis' in window) || typeof SpeechSynthesisUtterance === 'undefined') {{
            if (st) st.textContent = 'このブラウザは音声読み上げ非対応です（Edge/Chrome推奨）';
            return;
        }}
        window.speechSynthesis.cancel();
        activeAudioMode = 'speech';
        const utter = new SpeechSynthesisUtterance(VOICE_SCRIPT || '読み上げ原稿がありません。');
        utter.lang = 'ja-JP';
        utter.rate = getSelectedRate();
        const sel = document.getElementById('voiceSelect');
        if (sel && sel.value !== '' && jpVoices[Number(sel.value)]) {{
            utter.voice = jpVoices[Number(sel.value)];
        }}
        utter.onstart = () => {{ if (st) st.textContent = '🔊 ブラウザ音声で読み上げ中...'; }};
        utter.onend = () => {{ activeAudioMode = 'idle'; if (st) st.textContent = '✅ 読み上げが完了しました'; }};
        utter.onerror = () => {{ activeAudioMode = 'idle'; if (st) st.textContent = '⚠️ 音声再生を中断しました'; }};
        window.speechSynthesis.speak(utter);
    }}

    function playVoiceBriefing() {{
        const st = document.getElementById('voiceStatus');
        const a = getBriefingAudioEl();
        if (a && VOICE_AUDIO_META && VOICE_AUDIO_META.filename) {{
            if (typeof window !== 'undefined' && 'speechSynthesis' in window) {{
                window.speechSynthesis.cancel();
            }}
            try {{
                a.playbackRate = getSelectedRate();
                if (a.ended) a.currentTime = 0;
                const p = a.play();
                activeAudioMode = 'audio';
                if (st) st.textContent = '🎙️ Gemini自然音声を再生中...';
                if (p && typeof p.catch === 'function') {{
                    p.catch((err) => {{
                        if (activeAudioMode !== 'audio' || (err && err.name === 'AbortError')) return;
                        if (st) st.textContent = '⚠️ 自然音声を再生できなかったためブラウザ音声へ切替えます';
                        playBrowserSpeechFallback();
                    }});
                }}
                return;
            }} catch (e) {{
                playBrowserSpeechFallback();
                return;
            }}
        }}
        playBrowserSpeechFallback();
    }}

    function pauseResumeVoice() {{
        const st = document.getElementById('voiceStatus');
        const a = getBriefingAudioEl();
        if (a && activeAudioMode === 'audio') {{
            if (a.paused) {{
                a.playbackRate = getSelectedRate();
                const p = a.play();
                if (st) st.textContent = '🎙️ 再生を再開しました...';
                if (p && typeof p.catch === 'function') p.catch(() => {{}});
            }} else {{
                a.pause();
                if (st) st.textContent = '⏸ 一時停止中です（もう一度押すと再開）';
            }}
            return;
        }}
        if (typeof window === 'undefined' || !('speechSynthesis' in window)) return;
        if (window.speechSynthesis.paused) {{
            window.speechSynthesis.resume();
            if (st) st.textContent = '🔊 読み上げを再開しました...';
        }} else if (window.speechSynthesis.speaking) {{
            window.speechSynthesis.pause();
            if (st) st.textContent = '⏸ 一時停止中です（もう一度押すと再開）';
        }}
    }}

    function stopVoiceBriefing() {{
        const st = document.getElementById('voiceStatus');
        const a = getBriefingAudioEl();
        if (a) {{
            try {{ a.pause(); a.currentTime = 0; }} catch (e) {{}}
        }}
        if (typeof window !== 'undefined' && 'speechSynthesis' in window) {{
            window.speechSynthesis.cancel();
        }}
        activeAudioMode = 'idle';
        if (st) st.textContent = '⏹ 停止しました';
    }}

    // 4. 常時ディスプレイ表示向け 30分自動リロード制御
    let reloadTimer = null;
    function toggleAutoReload(enabled) {{
        if (reloadTimer) {{ clearInterval(reloadTimer); reloadTimer = null; }}
        try {{ localStorage.setItem('cockpit_auto_reload', enabled ? '1' : '0'); }} catch(e) {{}}
        if (enabled) {{
            reloadTimer = setInterval(() => location.reload(), 30 * 60 * 1000);
        }}
    }}

    document.addEventListener('DOMContentLoaded', () => {{
        renderSectorBars('ret_20d');
        PHYSICAL_AI_DATA.forEach(item => renderSimpleChart(item, 'pai'));
        WATCH_DATA.forEach(item => renderSimpleChart(item, 'watch'));
        if (typeof window !== 'undefined' && 'speechSynthesis' in window) {{
            loadJapaneseVoices();
            window.speechSynthesis.onvoiceschanged = loadJapaneseVoices;
        }}
        const aEl = getBriefingAudioEl();
        if (aEl) {{
            aEl.addEventListener('play', () => {{
                activeAudioMode = 'audio';
                applyVoiceRate();
                const st = document.getElementById('voiceStatus');
                if (st) st.textContent = '🎙️ Gemini自然音声を再生中...';
            }});
            aEl.addEventListener('ended', () => {{
                activeAudioMode = 'idle';
                const st = document.getElementById('voiceStatus');
                if (st) st.textContent = '✅ 読み上げが完了しました';
            }});
            aEl.addEventListener('error', () => {{
                const st = document.getElementById('voiceStatus');
                if (st) st.textContent = '⚠️ 自然音声の読込に失敗しました（「ブラウザ音声で聴く」も利用可）';
            }});
        }}
        try {{
            if (localStorage.getItem('cockpit_auto_reload') === '1') {{
                const chk = document.getElementById('autoReloadChk');
                if (chk) {{ chk.checked = true; toggleAutoReload(true); }}
            }}
        }} catch(e) {{}}
    }});
</script>
</body>
</html>
"""

    out_html_path = os.path.join(output_dir, "index.html")
    with open(out_html_path, "w", encoding="utf-8") as f:
        f.write(html_doc)
    return out_html_path
