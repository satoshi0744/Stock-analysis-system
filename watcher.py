import pandas as pd
import yfinance as yf
from datetime import datetime, timedelta, timezone
import time
import os

# AI連携モジュールのインポート（GitHub上にこれらのファイルが必要です）
from ai_analyzer import get_ai_analysis
from news_fetcher import fetch_recent_news
import json
from risk_reward import analyze_candlestick, calculate_risk_reward
from price_store import get_stock_df, summarize_long_term_context
from technical_calc import detect_holy_grail_and_n_pattern

JST = timezone(timedelta(hours=9))

WATCH_TICKERS = {
    "7203": "トヨタ自動車", "6758": "ソニーグループ", "8306": "三菱UFJ Fg", "9984": "ソフトバンクG", 
    "6861": "キーエンス", "8035": "東京エレクトロン", "9432": "NTT", "8058": "三菱商事", 
    "7974": "任天堂", "6146": "ディスコ", "4063": "信越化学工業", "8411": "みずほFg"
}

def load_watch_tickers():
    """watchlist.json があれば優先して読み込み、なければデフォルトの WATCH_TICKERS を返す。"""
    base_dir = os.path.dirname(os.path.abspath(__file__))
    wl_path = os.path.join(base_dir, "watchlist.json")
    if os.path.exists(wl_path):
        try:
            with open(wl_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data:
                return data
        except Exception:
            pass
    return WATCH_TICKERS

def generate_watch_comment(signals, rsi, position, ma25_trend, vol_ratio, rr_data=None, candle_data=None):
    """【APIキー未設定時のフォールバック用】従来の定型文エンジン"""
    comment = ""
    if "⚠️ [天井警戒型]" in "".join(signals):
        comment += "【🚨天井警戒】直近高値付近で上値が重く反落（ダブルトップ形成の兆し）しており、RSIも過熱圏から下落に転じました。急な調整下落リスクが高まっています。\n"
    elif "🔄 [底打ち確認型]" in "".join(signals):
        comment += "【🔄底打ち確認】直近安値を割らずに反発し、売られすぎ水準から反転しました。実配信トレースでは5営業日以内の短期リバウンドで高い勝率（77.8% / 平均+4.02%）が確認されていますが、10日目付近で二番底をつけやすいため短期利確を意識してください。\n"
    elif "🟢 [押し目拾い型]" in "".join(signals):
        comment += "【🎯押し目拾い（最安定主力）】主要な移動平均線（75日/200日）のサポート付近まで調整し陽線反発しました。実配信トレースでは5日後（勝率59.3% / 平均+1.17%）〜20日後（勝率60.4% / 平均+3.00%）と強気・調整両相場で最も安定した優位性が確認されています。\n"
    
    if "🌟 ゴールデンクロス発生" in signals:
        comment += "中期線(MA25)が長期線(MA75)を上抜けるゴールデンクロスも発生し、中長期的な上昇トレンドの形成を後押ししています。"
    elif "⚠️ デッドクロス発生" in signals:
        comment += "デッドクロスが発生しています（ただし遅行指標のため、実データ上は売られすぎからの短期反発も多く、安易な狼狽売りには注意）。"
    
    if not comment:
        if position == "200日線上":
            comment += "【順張り継続】200日線上で推移しており、基本的には上目線です。" + ("MA25も上向きで強い買い意欲を感じます。" if ma25_trend == "UP" else "ただし短期MAが下向きで、日柄調整の段階にあります。")
        else:
            comment += "【下落トレンド中】200日線の下で上値の重い展開です。" + ("底打ちの明確なサイン（MA5上抜け等）が出るまで様子見が賢明です。" if ma25_trend == "DOWN" else "短期MAが上向きに転じており、反転の初動の可能性があります。")

    if type(rsi) != str:
        if rsi >= 75 and "⚠️ [天井警戒型]" not in "".join(signals):
            comment += f" ただしRSI={rsi}と短期的な過熱サインが点灯中。高値掴みには注意してください。"

    if candle_data and candle_data.get('is_trap'):
        comment += f" （⚠️上ヒゲ率{candle_data.get('upper_wick_ratio',0)*100:.1f}%：高値警戒）"

    if rr_data:
        comment += f" [🛡️推奨SL: {rr_data['sl_price']:,}円 (-{rr_data['risk_pct']}%) / 🎯目標TP: {rr_data['tp_price']:,}円 / R/R 1:{rr_data['rr_ratio']}]"
            
    return comment

def process_watch_ticker(code, name, start_str, end_str, api_key, expected_date=None):
    max_retries = 3
    base_wait = 2

    for attempt in range(max_retries):
        try:
            # 初回登録時のみ500日取得して保存、以降は差分（その日のデータ）のみ積み重ねて取得
            df = get_stock_df(code, target_date_str=expected_date)
            
            if df.empty:
                if attempt < max_retries - 1:
                    time.sleep(base_wait * (2 ** attempt))
                    continue
                return {"code": code, "name": name, "error": True, "error_msg": "データ取得失敗"}
                
            # 欠損値（夜間プレースホルダーや未確定行）の除外
            df = df.dropna(subset=['Close'])
            
            if len(df) < 200:
                return {"code": code, "name": name, "error": True, "error_msg": "データ不足（新規上場など）"}

            # 日付照合ガード: 最終行が対象日でなければ、古いデータを当日扱いしない（リトライ後にエラー確定）
            if expected_date and df.index[-1].strftime('%Y-%m-%d') != expected_date:
                if attempt < max_retries - 1:
                    time.sleep(base_wait * (2 ** attempt))
                    continue
                return {"code": code, "name": name, "error": True,
                        "error_msg": f"対象日({expected_date})のデータ未反映（最新: {df.index[-1].strftime('%Y-%m-%d')}）"}
            
            df['MA5'] = df['Close'].rolling(window=5).mean()
            df['MA25'] = df['Close'].rolling(window=25).mean()
            df['MA75'] = df['Close'].rolling(window=75).mean()
            df['MA200'] = df['Close'].rolling(window=200).mean()
            
            df['High_20'] = df['High'].rolling(window=20).max().shift(1)
            df['Low_20'] = df['Low'].rolling(window=20).min().shift(1)
            
            delta = df['Close'].diff()
            gain = delta.where(delta > 0, 0).ewm(alpha=1/14, adjust=False).mean()
            loss = (-delta.where(delta < 0, 0)).ewm(alpha=1/14, adjust=False).mean()
            rs = gain / loss
            df['RSI'] = 100 - (100 / (1 + rs))
            
            latest = df.iloc[-1]
            prev = df.iloc[-2]
            
            if pd.isna(latest['Close']) or pd.isna(prev['Close']):
                return {"code": code, "name": name, "error": True, "error_msg": "終値データ欠損(NaN)"}
            
            price = int(latest['Close'])
            prev_close_val = float(prev['Close'])
            price_diff = int(latest['Close'] - prev_close_val)
            price_diff_pct = round((latest['Close'] - prev_close_val) / prev_close_val * 100.0, 2) if prev_close_val > 0 else 0.0
            rsi = round(latest['RSI'], 1)
            prev_rsi = round(prev['RSI'], 1) if pd.notna(prev['RSI']) else rsi
            ma200 = latest['MA200']
            
            rsi_diff = rsi - prev_rsi
            if rsi_diff > 2:
                rsi_trend = f"RSI 上昇 (+{round(rsi_diff, 1)})"
            elif rsi_diff < -2:
                rsi_trend = f"RSI 低下 ({round(rsi_diff, 1)})"
            else:
                rsi_trend = "RSI 横ばい"

            vol_avg20 = df['Volume'].rolling(window=20).mean().iloc[-2]
            vol_latest = latest['Volume']
            vol_comment = ""
            vol_ratio = 1.0
            if vol_avg20 > 0 and not pd.isna(vol_avg20):
                vol_ratio = vol_latest / vol_avg20
                if vol_ratio >= 2.0:
                    vol_comment = f"急増 ({round(vol_ratio, 1)}倍) "
                elif vol_ratio <= 0.5:
                    vol_comment = f"急減 ({round(vol_ratio, 1)}倍) "
            
            vol_text = f"{vol_comment}{vol_latest/10000:.1f}万株" if vol_latest < 100000000 else f"{vol_comment}{vol_latest/100000000:.1f}億株"

            position = "200日線上" if price >= ma200 else "200日線下"
            ma25_trend = "UP" if latest['MA25'] > prev['MA25'] else "DOWN"

            signals = []
            is_yosen = latest['Close'] > latest['Open']
            is_insen = latest['Close'] < latest['Open']
            
            if pd.notna(latest['High_20']):
                if latest['High'] >= latest['High_20'] * 0.97 and is_insen and prev_rsi >= 65 and rsi < prev_rsi:
                    signals.append("⚠️ [天井警戒型] ダブルトップ警戒")

            if pd.notna(latest['Low_20']) and pd.notna(latest['MA5']) and pd.notna(latest['MA25']):
                if (latest['Low'] <= latest['Low_20'] * 1.05 and 
                    latest['Low'] >= latest['Low_20'] and 
                    is_yosen and 
                    rsi <= 30 and 
                    latest['Close'] < latest['MA25'] * 0.95 and 
                    latest['Close'] > latest['MA5']):
                    signals.append("🔄 [底打ち確認型] W底反転(MA5上抜)")

            ma_support = False
            if pd.notna(latest['MA75']) and latest['Low'] <= latest['MA75'] * 1.03 and latest['Close'] > latest['MA75']:
                ma_support = True
            if pd.notna(latest['MA200']) and latest['Low'] <= latest['MA200'] * 1.03 and latest['Close'] > latest['MA200']:
                ma_support = True
                
            if ma_support and is_yosen:
                if "🔄 [底打ち確認型] W底反転(MA5上抜)" not in signals:
                    signals.append("🟢 [押し目拾い型] MA支持線反発")

            if prev['MA25'] <= prev['MA75'] and latest['MA25'] > latest['MA75']:
                signals.append("🌟 ゴールデンクロス発生")
            if prev['MA25'] >= prev['MA75'] and latest['MA25'] < latest['MA75']:
                signals.append("⚠️ デッドクロス発生")

            # ローソク足トラップ解析とリスクリワード算出
            candle_analysis = analyze_candlestick(df)
            rr_data = calculate_risk_reward(df)

            if candle_analysis.get('is_trap'):
                trap_label = candle_analysis['trap_reasons'][0] if candle_analysis['trap_reasons'] else "上ヒゲ警戒"
                signals.append(f"⚠️ [罠警戒] {trap_label}")

            # 聖杯 & N字ロールリバーサル判定
            pattern_res = detect_holy_grail_and_n_pattern(df)
            for sig in pattern_res.get('signals', []):
                signals.append(sig)

            if rr_data:
                signals.append(f"⚖️ R/R 1:{rr_data['rr_ratio']}")

            # 最新ニュースはAPIキーの有無にかかわらず取得し、メール・ダッシュボードでも参照可能にする
            news_list = fetch_recent_news(code, limit=3)

            # 💡 【追加】本物のAI (IPPO) による分析を実行
            if api_key:
                tech_data = {
                    'RSI': f"{rsi} ({rsi_trend})",
                    'ポジション': position,
                    'シグナル': ", ".join(signals) if signals else "特になし",
                    '出来高': vol_text
                }
                if rr_data:
                    tech_data['推奨損切り(SL)'] = f"{rr_data['sl_price']:,}円 (-{rr_data['risk_pct']}%)"
                    tech_data['目標利確(TP)'] = f"{rr_data['tp_price']:,}円 (+{rr_data['reward_pct']}%)"
                    tech_data['リスクリワード比'] = f"1 : {rr_data['rr_ratio']} ({rr_data['rr_eval']})"
                if candle_analysis:
                    tech_data['ローソク足特性'] = f"上ヒゲ率 {candle_analysis['upper_wick_ratio']*100:.1f}%"
                lt_ctx = summarize_long_term_context(df)
                if lt_ctx:
                    tech_data['直近1年(52週)レンジ'] = f"{lt_ctx['low_1y']:,}円 〜 {lt_ctx['high_1y']:,}円 (高値比 {lt_ctx['pct_from_1y_high']:+}%)"
                    tech_data[f"長期({lt_ctx['years_span']}年)レンジ位置"] = f"{lt_ctx['low_10y']:,}円 〜 {lt_ctx['high_10y']:,}円 (水準 {lt_ctx['pos_in_10y_range_pct']}%)" 

                ai_comment = get_ai_analysis(code, price, tech_data, news_list, api_key)
                if not ai_comment or "【APIエラー】" in ai_comment or len(ai_comment.strip()) < 10:
                    ai_comment = generate_watch_comment(signals, rsi, position, ma25_trend, vol_ratio, rr_data=rr_data, candle_data=candle_analysis)
            else:
                # APIキーがない場合は従来の定型文を使う
                ai_comment = generate_watch_comment(signals, rsi, position, ma25_trend, vol_ratio, rr_data=rr_data, candle_data=candle_analysis)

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

            return {
                "code": code, "name": name, "price": price, "price_diff": price_diff, "price_diff_pct": price_diff_pct,
                "rsi": rsi, "rsi_trend": rsi_trend, "vol_text": vol_text, "position": position, "signals": signals,
                "history_data": history_data, "ai_comment": ai_comment, "news": news_list, "error": False,
                "risk_reward": rr_data, "candlestick": candle_analysis
            }
        except Exception as e:
            if attempt < max_retries - 1:
                time.sleep(base_wait * (2 ** attempt)) 
            else:
                return {"code": code, "name": name, "error": True, "error_msg": f"取得失敗: {str(e)}"}

def analyze_watch_tickers(target_date_str=None):
    results = []
    
    if target_date_str:
        target_date = datetime.strptime(target_date_str, '%Y-%m-%d').replace(tzinfo=JST)
        end = target_date + timedelta(hours=23, minutes=59)
    else:
        end = datetime.now(JST)

    start = end - timedelta(days=500)
    start_str = start.strftime('%Y-%m-%d')
    end_str = (end + timedelta(days=1)).strftime('%Y-%m-%d')

    # 💡 【重要変更】APIキーを環境変数から取得
    api_key = os.environ.get("GEMINI_API_KEY")

    # 💡 【重要変更】API制限(15RPM)を回避するため、並列処理をやめて直列処理＋ウェイト(4秒)に変更
    tickers_map = load_watch_tickers()
    for code, name in tickers_map.items():
        res = process_watch_ticker(code, name, start_str, end_str, api_key, expected_date=target_date_str)
        results.append(res)
        if api_key:
            time.sleep(4) # AIに負荷をかけないための安全装置
            
    order = list(tickers_map.keys())
    results.sort(key=lambda x: order.index(x['code']))
            
    return results
