"""
Gemini 3.8 TTS（Free Tier対応）を用いた市場ブリーフィング自然音声生成モジュール。

特徴:
- 既存の GEMINI_API_KEY（無料枠）をそのまま流用し、追加コスト0円でスタジオ品質の日本語音声を生成。
- 優先フォールバック順: gemini-3.8-flash-tts -> gemini-3.8-flash-lite-tts
- デフォルト音声: Sulafat（温かみ・親しみのある語り口 / 環境変数 GEMINI_TTS_VOICE で変更可）
- 出力は常に `public/briefing_latest.mp3`（ffmpeg利用可能時）または `public/briefing_latest.wav` へ
  1ファイル上書き（リポジトリ肥大化防止）。
- 失敗・混雑・キー未設定時は例外を外へ漏らさず ok=False を返し、
  ダッシュボード側で自動的に Web Speech API（ブラウザ音声）へフォールバックする。
"""
import base64
import os
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone

import requests

JST = timezone(timedelta(hours=9))

INTERACTIONS_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/interactions"
DEFAULT_TTS_MODELS = [
    "gemini-3.8-flash-tts",
    "gemini-3.8-flash-lite-tts",
]
DEFAULT_TTS_VOICE = "Sulafat"
DEFAULT_TTS_STYLE = (
    "warm, calm, friendly Japanese market briefing host speaking clearly and naturally "
    "at a comfortable pace"
)
MIN_AUDIO_BYTES = 4096


def _get_tts_models():
    """無料枠許可リスト（DEFAULT_TTS_MODELS）の範囲内でTTSモデル優先順を返す（誤課金防止）。"""
    env_model = (os.environ.get("GEMINI_TTS_MODEL") or "").strip()
    models = []
    if env_model:
        if env_model in DEFAULT_TTS_MODELS:
            models.append(env_model)
        else:
            print(f"⚠️ [TTS] GEMINI_TTS_MODEL={env_model} は無料枠許可リスト外のため無視します。")
    for m in DEFAULT_TTS_MODELS:
        if m not in models:
            models.append(m)
    return models


def _extract_audio_from_interaction(res_json):
    """REST Interactions レスポンスJSONから最後の audio ブロック（data, mime_type）を取り出す。"""
    if not isinstance(res_json, dict):
        return None, None
    found_data = None
    found_mime = None
    for step in (res_json.get("steps") or []):
        if not isinstance(step, dict) or step.get("type") != "model_output":
            continue
        for item in (step.get("content") or []):
            if isinstance(item, dict) and item.get("type") == "audio" and item.get("data"):
                found_data = item.get("data")
                found_mime = item.get("mime_type") or "audio/wav"
    return found_data, found_mime


def _convert_wav_to_mp3(wav_path, mp3_path):
    """ffmpeg が利用可能であれば 24kHz mono 64kbps の軽量MP3へ変換する。"""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return False
    cmd = [
        ffmpeg_bin,
        "-y",
        "-i", wav_path,
        "-vn",
        "-ac", "1",
        "-ar", "24000",
        "-codec:a", "libmp3lame",
        "-b:a", "64k",
        mp3_path,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        return proc.returncode == 0 and os.path.exists(mp3_path) and os.path.getsize(mp3_path) >= MIN_AUDIO_BYTES
    except Exception as e:
        print(f"⚠️ [TTS] MP3変換をスキップしてWAVを使用します: {e}")
        return False


def generate_voice_briefing_audio(
    script_text,
    api_key,
    output_dir="public",
    voice=None,
    style=None,
    data_date=None,
    timeout=90,
):
    """
    Gemini 3.8 TTS で台本を音声化し、`output_dir/briefing_latest.(mp3|wav)` へアトミック保存する。
    """
    clean_text = str(script_text or "").strip()
    if not api_key:
        return {"ok": False, "reason": "APIキー未設定"}
    if not clean_text:
        return {"ok": False, "reason": "読み上げ台本が空です"}

    use_voice = (voice or os.environ.get("GEMINI_TTS_VOICE") or DEFAULT_TTS_VOICE).strip()
    use_style = (style or DEFAULT_TTS_STYLE).strip()
    os.makedirs(output_dir, exist_ok=True)

    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }

    last_error = "不明なエラー"
    audio_bytes = None
    used_model = None
    mime_type = "audio/wav"

    for model_name in _get_tts_models():
        payload = {
            "model": model_name,
            "input": [{
                "type": "user_input",
                "content": [{
                    "type": "text",
                    "text": clean_text,
                    "annotations": [{
                        "type": "speech_metadata",
                        "style": use_style,
                    }],
                }],
            }],
            "response_format": {"type": "audio", "mime_type": "audio/wav"},
            "generation_config": {
                "speech_config": [{"voice": use_voice}],
            },
        }
        try:
            resp = requests.post(INTERACTIONS_ENDPOINT, headers=headers, json=payload, timeout=timeout)
            if resp.status_code != 200:
                try:
                    err_msg = resp.json().get("error", {}).get("message", f"HTTP {resp.status_code}")
                except Exception:
                    err_msg = f"HTTP {resp.status_code}"
                last_error = f"{model_name}: {err_msg}"
                print(f"⚠️ [TTS] {model_name} 失敗 ({resp.status_code}) -> 次候補へ: {err_msg}")
                continue

            b64_data, got_mime = _extract_audio_from_interaction(resp.json())
            if not b64_data:
                last_error = f"{model_name}: 音声データが空でした"
                print(f"⚠️ [TTS] {model_name} 音声ブロック欠落 -> 次候補へ")
                continue

            decoded = base64.b64decode(b64_data)
            if len(decoded) < MIN_AUDIO_BYTES:
                last_error = f"{model_name}: 音声サイズが小さすぎます ({len(decoded)} bytes)"
                print(f"⚠️ [TTS] {last_error} -> 次候補へ")
                continue

            audio_bytes = decoded
            used_model = model_name
            mime_type = got_mime or "audio/wav"
            break
        except Exception as e:
            last_error = f"{model_name}: {e}"
            print(f"⚠️ [TTS] {model_name} 通信例外 -> 次候補へ: {e}")

    if not audio_bytes:
        return {"ok": False, "reason": last_error, "voice": use_voice}

    # 一時ファイル経由でアトミックに保存（破損時の既存ファイル保護）
    tmp_dir = tempfile.mkdtemp(prefix="tts_out_")
    try:
        tmp_wav = os.path.join(tmp_dir, "briefing.wav")
        with open(tmp_wav, "wb") as f:
            f.write(audio_bytes)

        tmp_mp3 = os.path.join(tmp_dir, "briefing.mp3")
        if _convert_wav_to_mp3(tmp_wav, tmp_mp3):
            out_filename = "briefing_latest.mp3"
            out_mime = "audio/mpeg"
            src_tmp = tmp_mp3
            stale_other = os.path.join(output_dir, "briefing_latest.wav")
        else:
            out_filename = "briefing_latest.wav"
            out_mime = mime_type
            src_tmp = tmp_wav
            stale_other = os.path.join(output_dir, "briefing_latest.mp3")

        out_path = os.path.join(output_dir, out_filename)
        tmp_out = out_path + ".tmp"
        size_bytes = os.path.getsize(src_tmp)
        try:
            shutil.copyfile(src_tmp, tmp_out)
            os.replace(tmp_out, out_path)
        except Exception:
            if os.path.exists(tmp_out):
                try:
                    os.remove(tmp_out)
                except Exception:
                    pass
            raise

        if os.path.exists(stale_other):
            try:
                os.remove(stale_other)
            except Exception:
                pass

        stamp = datetime.now(JST).strftime("%Y%m%d%H%M%S")
        print(
            f"🎙️ [TTS] Gemini自然音声生成完了: {out_filename} "
            f"({size_bytes / 1024:.1f} KB, model={used_model}, voice={use_voice})"
        )
        return {
            "ok": True,
            "filename": out_filename,
            "mime_type": out_mime,
            "size_bytes": size_bytes,
            "model": used_model,
            "voice": use_voice,
            "data_date": data_date or "",
            "cache_key": f"{data_date or 'latest'}_{stamp}",
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
