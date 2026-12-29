import pandas as pd
import yfinance as yf
from datetime import datetime, timedelta, timezone
import concurrent.futures
import time
import json
import re

# 🚨 新規追加インポート
import urllib.parse
import feedparser
import requests
from risk_reward import analyze_candlestick, calculate_risk_reward
from price_store import get_stock_df, summarize_long_term_context
from technical_calc import detect_holy_grail_and_n_pattern
from ai_analyzer import call_gemini_api

JST = timezone(timedelta(hours=9))

# ── 主要100銘柄ユニバース（東証プライム中核）──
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
    "6506": "安川電機", "8252": "丸井", "4188": "三菱ケミカル", "4661": "OLC", "7259": "アイシン"
}

def load_watchlist():
    try:
        with open("watchlist.json", "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"Watchlist load error: {e}")
        return {}

# 🚨 個別ニュース取得
def fetch_recent_news(ticker_code):
    query = urllib.parse.quote(f"{ticker_code} 株")
    url = f"https://news.google.com/rss/search?q={query}&hl=ja&gl=JP&ceid=JP:ja"
    news_list = []
    try:
        feed = feedparser.parse(url)
        for entry in feed.entries[:3]:
            news_list.append({"title": entry.title, "link": entry.link})
    except Exception:
        pass
    return news_list

# 🚨 マクロニュース取得
def fetch_top_macro_news(limit=3):
    url = "https://news.yahoo.co.jp/rss/topics/business.xml"
    news_list = []
    try:
        feed = feedparser.parse(url)
        for entry in feed.entries[:limit]:
            news_list.append({"title": entry.title, "link": entry.link})
    except Exception:
        pass
    return news_list

# 🚨 マクロデータ取得
def fetch_macro_data():
    tickers = {"日経平均": "^N225", "S&P500": "^GSPC", "SOX指数": "^SOX", "VIX恐怖指数": "^VIX", "ドル円": "JPY=X"}
    macro_info = {}
    for name, ticker in tickers.items():
        try:
            data = yf.download(ticker, period="5d", progress=False)
            if not data.empty:
                if isinstance(data.columns, pd.MultiIndex):
                    data.columns = [col[0] for col in data.columns]
                data = data.dropna(subset=['Close'])
                if len(data) >= 2:
                    latest = float(data['Close'].iloc[-1])
                    prev = float(data['Close'].iloc[-2])
                    diff = latest - prev
                    sign = "+" if diff > 0 else ""
                    macro_info[name] = f"{latest:,.2f} (前日比: {sign}{diff:,.2f})"
                elif len(data) == 1:
                    macro_info[name] = f"{float(data['Close'].iloc[-1]):,.2f}"
                else:
                    macro_info[name] = "N/A"
        except Exception:
            pass
    return macro_info

_VERDICT_HEADING_RE = re.compile(r"【?\s*最終判定\s*[:：][^<\r\n]*")
_GO_HEADING_RE = re.compile(r"【?\s*最終判定\s*[:：][^<\r\n]*(?:🟢|買い)[^<\r\n]*】?")


def parse_ai_verdict(ai_text):
    """二視点AI審査の本文から最終判定（GO / WAIT / SKIP）を抽出する（見出し行最優先）。"""
    if not ai_text:
        return "WAIT"
    m = _VERDICT_HEADING_RE.search(ai_text)
    if m:
        heading = m.group(0)
        if "見送り" in heading or "🔴" in heading:
            return "SKIP"
        if "様子見" in heading or "🟡" in heading:
            return "WAIT"
        if "買い" in heading or "🟢" in heading:
            return "GO"
    if "見送り推奨" in ai_text or "🔴" in ai_text:
        return "SKIP"
    if "様子見" in ai_text or "🟡" in ai_text:
        return "WAIT"
    if "買い検討" in ai_text or "🟢" in ai_text:
        return "GO"
    return "WAIT"

# 🚨 IPPOによる二視点AI審査（TradingAgents式：強気派 vs 慎重派 -> 最終判定）
def get_ai_bold_prediction(ticker_code, name, price, tech_data, api_key, rr_data=None, candle_data=None, market_text=""):
    if not api_key: return ""
    
    news_list = fetch_recent_news(ticker_code)
    macro_news_list = fetch_top_macro_news(limit=3)
    macro_data = fetch_macro_data()
    
    news_text = "\n".join([f"・{n['title']}" for n in news_list]) if news_list else "特になし"
    macro_text = "\n".join([f"・{k}: {v}" for k, v in macro_data.items()])
    macro_news_text = "\n".join([f"・{n['title']}" for n in macro_news_list]) if macro_news_list else "特になし"
    
    risk_info_lines = []
    if rr_data:
        risk_info_lines.append(f"撤退目安(損切りライン): {rr_data.get('sl_price', 0):,}円 (-{rr_data.get('risk_pct', 0)}% / {rr_data.get('sl_type', '')})")
        risk_info_lines.append(f"目標株価(利確目安): {rr_data.get('tp_price', 0):,}円 (+{rr_data.get('reward_pct', 0)}% / {rr_data.get('tp_type', '')})")
        risk_info_lines.append(f"損益バランス: 損1 : 益{rr_data.get('rr_ratio', 0)} ({rr_data.get('rr_eval', '')})")
    if candle_data:
        shape_eval = "陽線反発" if candle_data.get('is_pure_bullish') else "陰線/押し戻され懸念"
        risk_info_lines.append(f"ローソク足形状: 上ヒゲ率 {candle_data.get('upper_wick_ratio', 0)*100:.1f}% ({shape_eval})")
    risk_text = "\n".join([f"・{line}" for line in risk_info_lines]) if risk_info_lines else "特になし"

    prompt = f"""
対象銘柄:{ticker_code} {name} / 現在値:{price}円
日本株の全体地合い:{market_text or '不明'}
個別テクニカルデータ:{tech_data}
【重要】リスク管理・損益バランスデータ:
{risk_text}
直近ニュース（個別）:{news_text}
現在の世界マクロ経済データ:{macro_text}
【重要】現在の世界・国内トップニュース:{macro_news_text}

あなたはユーザーの資産を守る厳格な投資審査チーム（AI参謀「IPPO」）です。挨拶不要。
この銘柄はテクニカル条件を通過した候補ですが、「無理に買いを勧める（イエスマン）」ことは厳禁です。
強気派（買い根拠）と慎重派（買わない理由・リスク）の両面を突き合わせた上で、最終判定（買い検討／様子見／見送り推奨）を冷静に下してください。

※重要: ```html などのマークダウン記法は絶対に避け、純粋なHTMLタグとテキストのみを出力してください。
※大げさな煽り表現や未解説の専門用語（「聖杯」「ロールリバーサル」「ADX」「EMA」「SL」「TP」「R/R」等）は使わず、「約1か月線での反発」「撤退目安」「目標株価」「損益バランス」など直感的な日本語で表現してください。
※判定基準の厳守: 日経平均が200日線下の警戒局面にある、悪材料・決算跨ぎの急落リスクがある、あるいは過熱感・出来高不足などの明確な懸念がある場合は、遠慮なく「🟡 様子見・押し目待ち」または「🔴 見送り推奨」を選んでください。

【出力構成ルール】
1行目に必ず「<h4>【最終判定：🟢 買い検討】</h4>」「<h4>【最終判定：🟡 様子見・押し目待ち】</h4>」「<h4>【最終判定：🔴 見送り推奨】</h4>」のいずれか1つだけを出力し、その下に必ず行頭に「・」を置いた以下の4項目を簡潔な箇条書きで出力すること。
・【強気派（買う理由）】なぜ今が押し目・反発の買い場候補といえるのか（チャート位置・ニュース追い風）。
・【慎重派（買わない理由・リスク）】地合い・上値の重さ・悪材料・出来高など、失敗するシナリオを容赦なく指摘。
・【1〜4週間の見通し】想定通りに動いた場合の目標株価と値動きイメージ。
・【撤退目安】想定と逆行した場合にどの価格を割ったら損切りすべきか。
"""
    answer, _model, _err = call_gemini_api(prompt, api_key, timeout=30)
    if answer is not None:
        return answer.replace("\n・", "<br><br>・")
    return "【APIエラー】予測を取得できませんでした"

def generate_ai_comment(group, vol_ratio, is_yosen, is_above_ma200, rsi, is_breakout, rr_data=None, candle_data=None, signals=None, exclude_reasons=None):
    sig_text = " ".join(signals or [])
    comment = ""
    if group == "A":
        if "押し目拾い型" in sig_text:
            comment += f"【🎯押し目拾い型（厳格クリア）】出来高{vol_ratio}倍を伴い、直近高値から2%以上調整した位置で75日/200日支持線からの陽線反発を確認。過熱感もなく1週間〜1か月スイングの本命候補です。"
        elif "底打ち確認型" in sig_text:
            comment += f"【🔄底打ち確認型（短期反発狙い）】出来高{vol_ratio}倍で売られすぎ水準からの反転を確認。過去5年検証でも高勝率な短期反発パターンですが、10日目付近の二番底に注意し短期利確を意識してください。"
        elif ("聖杯" in sig_text) or ("一時押し目" in sig_text):
            comment += f"【🏆強い上昇の一時押し目（厳格クリア）】出来高{vol_ratio}倍を伴い、直近高値から一服した位置で約1か月線（20日線）からの反発を確認。過去5年検証で20日後に安定した優位性があるスイング本命候補です。"
        else:
            comment += f"【本命シグナル】出来高（{vol_ratio}倍）を伴い、厳格な押し目エントリー条件を満たしています。"
    else:
        if exclude_reasons:
            reason_str = "・".join(exclude_reasons[:2])
            comment += f"【参考ログ（本命見送り）】出来高{vol_ratio}倍で動きはあるものの、{reason_str}のため本命からは除外しました。"
        elif is_breakout:
            comment += f"【📌高値更新・一服待ち（参考）】出来高{vol_ratio}倍で20日高値を更新していますが、翌朝の飛び乗り買いは高値掴みになりやすいため本命枠から外しています。"
        else:
            comment += f"【動意確認（参考）】出来高は{vol_ratio}倍ですが、"
            if candle_data and candle_data.get("is_trap"):
                trap_msg = "、".join(candle_data.get("trap_reasons", []))
                comment += f"【⚠️ダマシ警戒】{trap_msg}のため本命から除外されました。"
            elif not is_yosen:
                comment += "前日高値を抜けきれず上値の重さが残ります。"
            elif not is_above_ma200:
                comment += "200日線の下にあり、長期トレンドは依然として下落・調整局面です。"
            else:
                comment += "過熱感・出来高・損益バランスの厳格フィルターにより本命からは外れました。"
    
    if type(rsi) != str:
        if rsi >= 70:
            comment += f" ただし、RSIが{rsi}と買われすぎ水準のため高値掴みには警戒が必要です。"
        elif rsi <= 30:
            comment += f" RSIは{rsi}と売られすぎ水準にあり、自律反発に優位性が見込めます。"
        elif group == "A" and 35 <= rsi < 65:
            comment += f" RSIも{rsi}と過熱感はなく、上値余地を狙いやすい水準です。"

    if rr_data:
        comment += f" [撤退目安: {rr_data['sl_price']:,}円 (-{rr_data['risk_pct']}%) / 目標株価: {rr_data['tp_price']:,}円 (+{rr_data['reward_pct']}%) / 損益比 1:{rr_data['rr_ratio']}]"

    return comment

def check_market_trend(start_str, end_str, expected_date=None):
    try:
        df = get_stock_df("^N225", target_date_str=expected_date)
        if df.empty:
            return False, "データ取得失敗", {}
        
        df = df.dropna(subset=['Close'])
        if len(df) < 200:
            return False, "判定不能", {}
        # 日付照合ガード: 日経平均の最終行が対象日でなければ相場判定に使わない
        last_date = df.index[-1].strftime('%Y-%m-%d')
        if expected_date and last_date != expected_date:
            return False, f"対象日({expected_date})の日経平均データ未反映（最新: {last_date}）", {}
        
        df['MA5'] = df['Close'].rolling(window=5).mean()
        df['MA25'] = df['Close'].rolling(window=25).mean()
        df['MA200'] = df['Close'].rolling(window=200).mean()
        
        latest = df.iloc[-1]
        prev = df.iloc[-2]
        
        is_above_ma200 = bool(latest['Close'] > latest['MA200'])
        is_above_ma25 = bool(latest['Close'] > latest['MA25'])
        is_above_ma5 = bool(latest['Close'] > latest['MA5'])
        is_falling = bool(latest['Close'] < prev['Close'])
        
        if is_above_ma200 and is_above_ma25:
            is_good, text = True, "🟩 良好 (中期・長期トレンド上向き)"
        elif is_above_ma200 and not is_above_ma25:
            is_good, text = False, "🟨 調整局面 (日経平均 25日線下・短期調整)"
        else:
            is_good, text = False, "⚠️ 警戒 (日経平均 200日線下)"
            
        nikkei_data = {
            "open": int(latest['Open']),
            "high": int(latest['High']),
            "low": int(latest['Low']),
            "close": int(latest['Close']),
            "diff": int(latest['Close'] - prev['Close']),
            "is_above_ma200": is_above_ma200,
            "ma200": int(round(float(latest['MA200']))),
        }
        return is_good, text, nikkei_data
    except Exception:
        return False, "データ取得エラー", {}

def process_ticker(code, name, start_str, end_str, is_good_market, expected_date=None):
    max_retries = 3
    base_wait = 2
    for attempt in range(max_retries):
        try:
            df = get_stock_df(code, target_date_str=expected_date)
            if df.empty:
                if attempt < max_retries - 1:
                    time.sleep(base_wait * (2 ** attempt))
                    continue
                return {"status": "missing_data", "code": code, "name": name}
            
            df = df.dropna(subset=['Close'])
            if len(df) < 200:
                return {"status": "insufficient_history", "code": code, "name": name}
            # 日付照合ガード: 最終行が対象日でなければ採用しない（リトライ後に欠損カウント）
            if expected_date and df.index[-1].strftime('%Y-%m-%d') != expected_date:
                if attempt < max_retries - 1:
                    time.sleep(base_wait * (2 ** attempt))
                    continue
                return {"status": "missing_data", "code": code, "name": name}
            df['MA25'] = df['Close'].rolling(window=25).mean()
            df['MA75'] = df['Close'].rolling(window=75).mean()
            df['MA200'] = df['Close'].rolling(window=200).mean()
            df['High_20'] = df['High'].rolling(window=20).max().shift(1)
            
            latest = df.iloc[-1]
            prev = df.iloc[-2]
            
            vol_avg20 = df['Volume'].rolling(window=20).mean().iloc[-2]
            if vol_avg20 == 0 or pd.isna(vol_avg20):
                return {"status": "ok_no_signal", "code": code}
            
            vol_ratio = latest['Volume'] / vol_avg20
            
            # 聖杯（ホーリー・グレイル）& N字ロールリバーサルの判定
            pattern_res = detect_holy_grail_and_n_pattern(df)
            is_holy_grail = pattern_res.get('is_holy_grail', False)
            is_n_pattern = pattern_res.get('is_n_pattern', False)

            # 押し目拾い型（MA75/MA200支持線からの陽線反発）の判定
            is_bull_candle = bool(latest['Close'] > latest['Open'])
            ma75_sup = bool(pd.notna(latest['MA75']) and latest['Low'] <= latest['MA75'] * 1.03 and latest['Close'] > latest['MA75'])
            ma200_sup = bool(pd.notna(latest['MA200']) and latest['Low'] <= latest['MA200'] * 1.03 and latest['Close'] > latest['MA200'])
            is_pullback = (ma75_sup or ma200_sup) and is_bull_candle

            if vol_ratio >= 1.5 or is_holy_grail or is_n_pattern or (is_pullback and vol_ratio >= 1.2):
                if pd.isna(latest['Close']) or pd.isna(prev['Close']):
                    return {"status": "ok_no_signal", "code": code}
                price_diff = int(latest['Close'] - prev['Close'])
                price = int(latest['Close'])
                ma200 = latest['MA200']
                is_yosen = latest['Close'] > prev['High']
                is_above_ma200 = price > ma200
                is_breakout = latest['Close'] > latest['High_20'] if pd.notna(latest['High_20']) else False
                
                # ローソク足トラップ解析とリスクリワード算出
                candle_analysis = analyze_candlestick(df)
                rr_data = calculate_risk_reward(df)

                if vol_ratio >= 1.5:
                    vol_label = f"🔥 出来高急増 ({round(vol_ratio, 1)}倍)"
                elif vol_ratio >= 1.0:
                    vol_label = f"出来高 ({round(vol_ratio, 1)}倍・平均以上)"
                else:
                    vol_label = f"出来高少なめ ({round(vol_ratio, 1)}倍)"
                signals = [vol_label]
                if is_breakout:
                    if not candle_analysis.get('is_trap'):
                        signals.append("📌 [高値更新・押し目待ち] 20日高値更新")
                    else:
                        signals.append("⚠️ [高値更新・上ヒゲ警戒]")
                elif is_yosen:
                    signals.append("📈 前日高値抜け")
                
                if is_above_ma200:
                    signals.append("🟩 200日線上")

                if candle_analysis.get('is_trap'):
                    trap_label = candle_analysis['trap_reasons'][0] if candle_analysis['trap_reasons'] else "上ヒゲ警戒"
                    signals.append(f"⚠️ [罠警戒] {trap_label}")

                # 聖杯・N字ロールリバーサルシグナルの追加
                for sig in pattern_res.get('signals', []):
                    signals.append(sig)

                if rr_data:
                    signals.append(f"⚖️ R/R 1:{rr_data['rr_ratio']}")

                df_clean = df.dropna(subset=['Open', 'High', 'Low', 'Close']).tail(120)
                history_data = []
                for date_index, row in df_clean.iterrows():
                    history_data.append({
                        "time": date_index.strftime('%Y-%m-%d'),
                        "open": float(row['Open']),
                        "high": float(row['High']),
                        "low": float(row['Low']),
                        "close": float(row['Close']),
                        "volume": float(row['Volume']),
                        "ma25": float(row['MA25']) if pd.notna(row['MA25']) else None,
                        "ma75": float(row['MA75']) if pd.notna(row['MA75']) else None,
                        "ma200": float(row['MA200']) if pd.notna(row['MA200']) else None
                    })

                delta = df['Close'].diff()
                gain = delta.where(delta > 0, 0).ewm(alpha=1/14, adjust=False).mean()
                loss = (-delta.where(delta < 0, 0)).ewm(alpha=1/14, adjust=False).mean()
                rs = gain / loss
                df['RSI'] = 100 - (100 / (1 + rs))
                
                rsi = round(df.iloc[-1]['RSI'], 1)
                prev_rsi = round(df.iloc[-2]['RSI'], 1) if pd.notna(df.iloc[-2]['RSI']) else rsi
                rsi_diff = rsi - prev_rsi
                if rsi_diff > 2: rsi_trend = f"RSI 上昇 (+{round(rsi_diff, 1)})"
                elif rsi_diff < -2: rsi_trend = f"RSI 低下 ({round(rsi_diff, 1)})"
                else: rsi_trend = "RSI 横ばい"

                vol_latest = latest['Volume']
                if vol_ratio >= 2.0: vol_comment = f"急増 ({round(vol_ratio, 1)}倍) "
                elif vol_ratio <= 0.5: vol_comment = f"急減 ({round(vol_ratio, 1)}倍) "
                else: vol_comment = ""
                vol_text = f"{vol_comment}{vol_latest/10000:.1f}万株" if vol_latest < 100000000 else f"{vol_comment}{vol_latest/100000000:.1f}億株"

                # 直近10日高値（当日除く）からの押し目幅(%)を算出（高値圏の飛び乗りを除外するため）
                high_10_prev = float(df['High'].iloc[-11:-1].max()) if len(df) >= 11 else float(df['High'].iloc[:-1].max())
                pullback_from_h10_pct = ((high_10_prev - float(latest['Close'])) / high_10_prev * 100.0) if (pd.notna(high_10_prev) and high_10_prev > 0) else 0.0

                # 底打ち条件（出来高1.5倍以上の反転確認）
                is_reversal = bool(rsi <= 30 and latest['Close'] < latest['MA25'] * 0.95 and latest['Close'] > latest['Open'] and vol_ratio >= 1.5)
                if is_reversal:
                    signals.append("🔄 [底打ち確認型] RSI低位・MA25乖離")
                elif is_pullback:
                    signals.append("🟢 [押し目拾い型] MA支持線反発")

                # A群（本命）判定 v2（2022〜2026年 5年間10,857件の実データ検証に基づく厳格ルール）:
                # 1. 出来高1.0倍未満（薄商いダマシ）を本命から完全排除
                # 2. RSI過熱（聖杯65以上・押し目拾い60以上）を本命から排除
                # 3. 20日高値更新との同時点灯（飛び乗り高値掴み）を本命から排除
                # 4. 直近10日高値から2%以上しっかり調整した「本物の押し目」のみ本命採用
                # 5. ゆるいN字単体はPF低迷のため本命から降格しB群参考ログへ
                is_pure_bull = candle_analysis.get('is_pure_bullish', False)
                not_trap = not candle_analysis.get('is_trap', True)
                good_rr = (rr_data is None or rr_data.get('rr_ratio', 0) >= 1.2)
                has_pullback_room = (pullback_from_h10_pct >= 2.0)

                is_pullback_a = (
                    is_pullback and vol_ratio >= 1.2 and is_above_ma200
                    and is_pure_bull and not_trap and good_rr
                    and (rsi < 60.0) and (not is_breakout) and has_pullback_room
                )
                is_grail_a = (
                    is_holy_grail and vol_ratio >= 1.0 and is_above_ma200
                    and is_pure_bull and not_trap and good_rr
                    and (rsi < 65.0) and (not is_breakout) and has_pullback_room
                )
                is_reversal_a = (is_reversal and is_pure_bull and not_trap)

                group = "A" if (is_pullback_a or is_grail_a or is_reversal_a) else "B"

                exclude_reasons = []
                if group == "B":
                    if vol_ratio < 1.0:
                        exclude_reasons.append(f"出来高不足({round(vol_ratio, 1)}倍・平均未満)")
                    if is_breakout:
                        exclude_reasons.append("20日高値更新済み(飛び乗り警戒)")
                    if rsi >= 65.0:
                        exclude_reasons.append(f"過熱感あり(RSI {rsi})")
                    if (is_pullback or is_holy_grail) and not has_pullback_room and not is_breakout:
                        exclude_reasons.append("押し目幅が浅い(直近高値付近)")
                    if is_n_pattern and not (is_pullback or is_holy_grail or is_reversal):
                        exclude_reasons.append("N字単独は参考枠(厳選対象外)")

                ai_comment = generate_ai_comment(
                    group, round(float(vol_ratio), 1), is_yosen, is_above_ma200, rsi, is_breakout,
                    rr_data=rr_data, candle_data=candle_analysis, signals=signals,
                    exclude_reasons=exclude_reasons
                )
                
                return {"status": "signal", "group": group, "data": {
                    "code": code, "name": name, "price": price, "vol_ratio": round(float(vol_ratio), 1),
                    "price_diff": price_diff, "signals": signals, "history_data": history_data,
                    "position": "200日線上" if is_above_ma200 else "200日線下",
                    "rsi": rsi, "rsi_trend": rsi_trend, "vol_text": vol_text, "ai_comment": ai_comment,
                    "risk_reward": rr_data, "candlestick": candle_analysis,
                    "pullback_from_h10_pct": round(float(pullback_from_h10_pct), 2),
                    "logic_version": "v2",
                }}
            return {"status": "ok_no_signal", "code": code}
        except Exception:
            if attempt < max_retries - 1:
                time.sleep(base_wait * (2 ** attempt))
            else:
                return {"status": "missing_data", "code": code, "name": name}

def apply_risk_gate(market_text, nikkei_data, scan_a):
    """
    Phase 3 柱④ 案A（Plain-code Risk Gate：地合い警戒時の決定論的ソフト制御）。
    日経平均200日線割れ時は以下を Pure Python コード側で物理強制する:
      1. risk_gate_mode = "CAUTION_OBSERVE_ONLY" を設定し、A群全銘柄（scan_a[1:]含む）へ付与
      2. scan_a[0]（一推し）の ai_verdict 上限を強制的に "WAIT" へキャップ（"GO" 禁止、"SKIP" は維持）
      3. AI本文が "GO" 表現のまま矛盾しないよう、先頭に決定論的注記バナーを挿入
    """
    nk = nikkei_data if isinstance(nikkei_data, dict) else {}
    is_nk_below_200 = (nk.get("is_above_ma200") is False) or ("200日線下" in str(market_text or ""))
    risk_gate_mode = "CAUTION_OBSERVE_ONLY" if is_nk_below_200 else "NORMAL"

    for item in (scan_a or []):
        if isinstance(item, dict):
            item["risk_gate_mode"] = risk_gate_mode

    if scan_a and isinstance(scan_a[0], dict):
        top_pick = scan_a[0]
        raw_verdict = top_pick.get("ai_verdict") or "WAIT"
        top_pick["raw_ai_verdict"] = raw_verdict
        if risk_gate_mode == "CAUTION_OBSERVE_ONLY":
            bp = top_pick.get("bold_prediction") or ""
            bp_replaced, n_sub = _GO_HEADING_RE.subn(
                "【最終判定：🟡 様子見・観察専用（地合い警戒ゲートにより自動引き下げ）】",
                bp,
            )
            bp_was_capped = n_sub > 0
            needs_cap = (raw_verdict == "GO") or bp_was_capped
            if needs_cap:
                if raw_verdict != "SKIP":
                    top_pick["ai_verdict"] = "WAIT"
                top_pick["ai_verdict_capped"] = True
                cap_notice = (
                    "<div style='background:rgba(244,67,54,0.18);border:1px solid #ff5252;color:#ffcdd2;"
                    "padding:8px 10px;border-radius:4px;margin-bottom:10px;font-weight:bold;'>"
                    "🛡️ リスクゲート自動制御：日経平均200日線割れ（警戒局面）のため、AI強気判定を「🟡 様子見・観察専用」へ自動引き下げしました。"
                    "</div>"
                )
                if bp_replaced:
                    if "リスクゲート自動制御：" not in bp_replaced:
                        bp_replaced = cap_notice + bp_replaced
                    top_pick["bold_prediction"] = bp_replaced
            else:
                top_pick["ai_verdict_capped"] = False
        else:
            top_pick["ai_verdict_capped"] = False

    return risk_gate_mode


# 🚨【修正】api_key を受け取るように変更
def scan_b_type(target_date_str=None, api_key=""):
    universe = SCAN_UNIVERSE if SCAN_UNIVERSE else load_watchlist()
    if not universe:
        return {"market_info": {"is_good": False, "text": "銘柄リスト読込エラー", "nikkei_data": {}, "risk_gate_mode": "NORMAL"}, "scan_a": [], "scan_b": []}
    
    if target_date_str:
        target_date = datetime.strptime(target_date_str, '%Y-%m-%d').replace(tzinfo=JST)
        end = target_date + timedelta(hours=23, minutes=59)
    else:
        end = datetime.now(JST)

    start_str = (end - timedelta(days=500)).strftime('%Y-%m-%d')
    end_str = (end + timedelta(days=1)).strftime('%Y-%m-%d')
    
    is_good_market, market_text, nikkei_data = check_market_trend(start_str, end_str, target_date_str)
    
    scan_a = []
    scan_b = []
    ok_count = 0
    missing_codes = []
    
    # 外部データ取得のアクセス集中によるブロックを防ぐため並列数を3に抑制
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        futures = {executor.submit(process_ticker, code, name, start_str, end_str, is_good_market, target_date_str): code for code, name in universe.items()}
        for future in concurrent.futures.as_completed(futures):
            code = futures[future]
            result = future.result()
            if not result or result.get("status") == "missing_data":
                missing_codes.append(code)
                continue
            ok_count += 1
            if result.get("status") == "signal":
                if result["group"] == "A":
                    scan_a.append(result["data"])
                elif result["group"] == "B":
                    scan_b.append(result["data"])

    total_universe = len(universe)
    scan_stats = {
        "total": total_universe,
        "ok": ok_count,
        "missing": len(missing_codes),
        "missing_codes": sorted(missing_codes),
    }
    print(f"📊 市場スキャン取得統計: 当日データ正常 {ok_count}/{total_universe} 銘柄（欠損 {len(missing_codes)} 銘柄）")

    # 🚨【新規追加】A群から「一推し候補」を1つ選定し、二視点AI審査（強気派 vs 慎重派）を実行
    if scan_a:
        # 実績信頼度優先（底打ち > 20日線押し目 > 押し目拾い）＋出来高倍率・過熱感の低さで並び替え
        def _rank_scan_a(item):
            s_txt = " ".join(item.get('signals', []))
            prio = 0
            if "底打ち確認型" in s_txt:
                prio = 3
            elif ("聖杯" in s_txt) or ("一時押し目" in s_txt):
                prio = 2
            elif "押し目拾い型" in s_txt:
                prio = 1
            rsi_val = item.get('rsi')
            rsi_bonus = -float(rsi_val) if isinstance(rsi_val, (int, float)) else -50.0
            return (prio, item.get('vol_ratio', 0), rsi_bonus)

        scan_a = sorted(scan_a, key=_rank_scan_a, reverse=True)
        top_pick = scan_a[0]
        top_pick['is_top_pick'] = True
        if api_key:
            lt_df = get_stock_df(top_pick['code'], target_date_str=target_date_str)
            lt_ctx = summarize_long_term_context(lt_df)
            lt_str = f", 52週高安:{lt_ctx['low_1y']:,}-{lt_ctx['high_1y']:,}円, 10年レンジ位置:{lt_ctx['pos_in_10y_range_pct']}%" if lt_ctx else ""
            pb_str = f", 直近10日高値からの押し目幅:-{top_pick.get('pullback_from_h10_pct', 0)}%"
            tech_data = f"RSI:{top_pick.get('rsi')}, 出来高:{top_pick.get('vol_text')}({top_pick.get('vol_ratio')}倍){pb_str}, シグナル:{','.join(top_pick.get('signals', []))}{lt_str}"
            bold_comment = get_ai_bold_prediction(
                top_pick['code'], top_pick['name'], top_pick['price'], tech_data, api_key,
                rr_data=top_pick.get('risk_reward'), candle_data=top_pick.get('candlestick'),
                market_text=market_text
            )
            top_pick['bold_prediction'] = bold_comment
            top_pick['ai_verdict'] = parse_ai_verdict(bold_comment)
        else:
            top_pick['ai_verdict'] = "GO" if is_good_market else "WAIT"

    risk_gate_mode = apply_risk_gate(market_text, nikkei_data, scan_a)

    return {
        "market_info": {
            "is_good": is_good_market,
            "text": market_text,
            "nikkei_data": nikkei_data,
            "risk_gate_mode": risk_gate_mode,
            "is_above_ma200": nikkei_data.get("is_above_ma200") if isinstance(nikkei_data, dict) else None,
        },
        "scan_a": scan_a,
        "scan_b": scan_b,
        "scan_stats": scan_stats,
    }