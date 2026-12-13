import os
import requests

# 無料枠（Free Tier）で利用可能な最新世代モデルの優先フォールバック順（2026年12月公式確認済み）
# 有料専用モデル（gemini-4-argon / gemini-4-neon 等）は誤課金防止のため含めない
DEFAULT_FREE_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
]

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"


def get_model_candidates():
    """環境変数 GEMINI_MODEL が指定されていれば先頭にし、重複を除いた候補リストを返す。"""
    env_model = (os.environ.get("GEMINI_MODEL") or "").strip()
    candidates = []
    if env_model:
        candidates.append(env_model)
    for m in DEFAULT_FREE_MODELS:
        if m not in candidates:
            candidates.append(m)
    return candidates


def call_gemini_api(prompt, api_key, timeout=30):
    """
    Gemini REST API（v1beta）の共通呼び出し関数。
    先頭モデルが利用不可・混雑（404/429/503等）の場合は次候補へ自動フォールバックし、
    実際に使用されたモデル名をログへ明示出力する。
    """
    if not api_key:
        return None, None, "APIキー未設定"

    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    last_error = "不明なエラー"

    for model_name in get_model_candidates():
        url = f"{GEMINI_API_BASE}/{model_name}:generateContent?key={api_key}"
        try:
            response = requests.post(url, json=payload, timeout=timeout)
            if response.status_code == 200:
                res_data = response.json()
                answer = res_data["candidates"][0]["content"]["parts"][0]["text"]
                answer = answer.replace("```html\n", "").replace("```html", "").replace("```", "").strip()
                print(f"🤖 [Gemini] 生成成功 (model={model_name})")
                return answer, model_name, None

            try:
                err_msg = response.json().get("error", {}).get("message", f"HTTP {response.status_code}")
            except Exception:
                err_msg = f"HTTP {response.status_code}"
            last_error = f"{model_name}: {err_msg}"
            print(f"⚠️ [Gemini] {model_name} 失敗 ({response.status_code}) -> 次候補へフォールバック: {err_msg}")
        except Exception as e:
            last_error = f"{model_name}: {e}"
            print(f"⚠️ [Gemini] {model_name} 通信エラー -> 次候補へフォールバック: {e}")

    return None, None, last_error


def get_ai_analysis(ticker_code, current_price, tech_data, news_list, api_key):
    if not api_key:
        return "APIキー未設定"

    news_text = "\n".join([f"・{n['title']}" for n in news_list]) if news_list else "特になし"

    # 💡 専門用語をかみ砕き、チャートのポイントと今後の見通しをわかりやすく伝えるプロンプト
    prompt = f"""
    銘柄:{ticker_code} / 現在値:{current_price}円
    テクニカルデータ:{tech_data}
    ニュース:{news_text}
    
    あなたはユーザーの投資判断を支えるAI参謀「IPPO」です。挨拶不要。
    提供されたデータを統合分析し、専門用語をできるだけ平易な日本語に言い換えて、以下の構成で出力してください。
    ※重要: ```html などのマークダウン記法は絶対に避け、純粋なHTMLタグとテキストのみを出力してください。
    ※「聖杯」「ロールリバーサル」「ADX」「EMA」などの難解なカタカナ・英語略語はそのまま使わず、「約1か月線での反発」「前の高値が支えに転換」「トレンドの勢い」など直感的な日本語で表現してください。

    【出力構成ルール】
    1. 最初に「<h4>📊 チャートの現在地</h4>」をつけ、重要な数値を3〜4点の箇条書き（<ul><li>）で端的に整理すること。
       - 「撤退目安（損切りライン）」「目標株価（利確目安）」「損益バランス」が含まれている場合は必ずわかりやすく明記すること。
    2. その下に「<h4>💡 IPPOの見通し・判断ポイント</h4>」をつけ、200文字程度で以下を結論先行で語ること。
       - チャート上の注目ポイント（今どういう位置・流れにあるか）
       - 今後1〜4週間の見通し（上がりやすい展開か、上値が重く様子見すべきか）
       - どの価格を割ったら撤退（シナリオ崩れ）と見るか
    """

    answer, _model, err = call_gemini_api(prompt, api_key, timeout=30)
    if answer is not None:
        return answer
    return f"<div style='color:#ff4d4d;'>【APIエラー】<br>理由: {err}</div>"
