import requests

def get_ai_analysis(ticker_code, current_price, tech_data, news_list, api_key):
    if not api_key: return "APIキー未設定"

    model_name = "gemini-2.5-flash"
    url = f"https://generativelanguage.googleapis.com/v1/models/{model_name}:generateContent?key={api_key}"
    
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

    payload = {"contents": [{"parts": [{"text": prompt}]}]}

    try:
        response = requests.post(url, json=payload, timeout=30)
        res_data = response.json()

        if response.status_code == 200:
            answer = res_data['candidates'][0]['content']['parts'][0]['text']
            # 装飾タグの強制除去
            answer = answer.replace("```html\n", "").replace("```html", "").replace("```", "").strip()
            return answer
        else:
            err_msg = res_data.get('error', {}).get('message', '不明なエラー')
            return f"<div style='color:#ff4d4d;'>【APIエラー】<br>理由: {err_msg}</div>"

    except Exception as e:
        return f"<p style='color:red;'>通信エラー: {str(e)}</p>"