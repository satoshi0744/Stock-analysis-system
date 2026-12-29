"""
信頼できる発信者（trusted_sources.json）＆ フィジカルAI最新トレンド収集モジュール。

設計方針:
- 有料メルマガ等のペイウォール内コンテンツは規約・アクセス制御遵守のため一切取得しない。
- YouTube公式RSS（チャンネルID直接、または@handleページからの動的ID解決）および
  Google News公開RSSのみを無料・標準ライブラリ完結で安全巡回する。
"""
import json
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


def _call_gemini(prompt, api_key, timeout=25):
    try:
        from ai_analyzer import call_gemini_api
        return call_gemini_api(prompt, api_key, timeout=timeout)
    except Exception as e:
        return None, None, str(e)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SOURCES_PATH = os.path.join(BASE_DIR, "trusted_sources.json")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def load_trusted_sources(path=DEFAULT_SOURCES_PATH):
    if not os.path.exists(path):
        return {"curators": []}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {"curators": []}
    except Exception:
        return {"curators": []}


def _http_get_text(url, timeout=10):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def _resolve_youtube_channel_id(handle_url, timeout=10):
    """YouTube の @handle ページから公式 channelId (UC...) を動的抽出する。"""
    try:
        html = _http_get_text(handle_url, timeout=timeout)
        for pattern in (
            r'<meta\s+itemprop="identifier"\s+content="(UC[a-zA-Z0-9_-]{20,})"',
            r'"channelId"\s*:\s*"(UC[a-zA-Z0-9_-]{20,})"',
            r'"externalId"\s*:\s*"(UC[a-zA-Z0-9_-]{20,})"',
        ):
            m = re.search(pattern, html)
            if m:
                return m.group(1)
    except Exception:
        pass
    return None


def _parse_feed_xml(xml_text, source_label="", limit=3):
    """Atom（YouTube）および RSS 2.0（Google News / note等）を標準ライブラリで安全パースする。"""
    items = []
    if not xml_text:
        return items
    try:
        root = ET.fromstring(xml_text.encode("utf-8"))
    except Exception:
        return items

    # 1. Atom (YouTube feeds/videos.xml)
    atom_ns = "{http://www.w3.org/2005/Atom}"
    entries = root.findall(f"{atom_ns}entry")
    if entries:
        for e in entries[:limit]:
            t_el = e.find(f"{atom_ns}title")
            l_el = e.find(f"{atom_ns}link")
            p_el = e.find(f"{atom_ns}published") or e.find(f"{atom_ns}updated")
            title = (t_el.text or "").strip() if t_el is not None else ""
            link = (l_el.attrib.get("href") or "").strip() if l_el is not None else ""
            pub = (p_el.text or "").strip()[:10] if p_el is not None else ""
            if title:
                items.append({
                    "title": title,
                    "link": link,
                    "published": pub,
                    "source_label": source_label,
                })
        return items

    # 2. RSS 2.0 (Google News / note / ブログ)
    for it in root.findall(".//item")[:limit]:
        t_el = it.find("title")
        l_el = it.find("link")
        p_el = it.find("pubDate")
        title = (t_el.text or "").strip() if t_el is not None else ""
        link = (l_el.text or "").strip() if l_el is not None else ""
        pub_raw = (p_el.text or "").strip() if p_el is not None else ""
        # pubDate を読みやすい短い表記へ
        pub_short = pub_raw[:16] if pub_raw else ""
        if title:
            items.append({
                "title": title,
                "link": link,
                "published": pub_short,
                "source_label": source_label,
            })
    return items


def _fetch_source_items(src, max_items=3, timeout=10):
    stype = src.get("type", "")
    label = src.get("label", stype)
    try:
        if stype == "youtube_channel":
            cid = src.get("channel_id", "").strip()
            if not cid:
                return []
            xml_txt = _http_get_text(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}", timeout=timeout)
            return _parse_feed_xml(xml_txt, source_label=label, limit=max_items)
        if stype == "youtube_handle":
            url = src.get("url") or f"https://www.youtube.com/{src.get('handle', '')}"
            cid = _resolve_youtube_channel_id(url, timeout=timeout)
            if not cid:
                return []
            xml_txt = _http_get_text(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}", timeout=timeout)
            return _parse_feed_xml(xml_txt, source_label=label, limit=max_items)
        if stype == "google_news":
            q = urllib.parse.quote(src.get("query", ""))
            if not q:
                return []
            xml_txt = _http_get_text(
                f"https://news.google.com/rss/search?q={q}&hl=ja&gl=JP&ceid=JP:ja", timeout=timeout
            )
            return _parse_feed_xml(xml_txt, source_label=label, limit=max_items)
        if stype == "rss":
            url = src.get("url", "").strip()
            if not url:
                return []
            xml_txt = _http_get_text(url, timeout=timeout)
            return _parse_feed_xml(xml_txt, source_label=label, limit=max_items)
    except Exception:
        return []
    return []


def summarize_trusted_trends(curators_out, api_key=""):
    """信頼発信者・フィジカルAI最新トピックを3行の平易な日本語で要約する。"""
    headlines = []
    for c in curators_out:
        for it in c.get("items") or []:
            headlines.append(f"[{c['name']}] {it['title']}")
    if not headlines:
        return "最新トピックの取得待機中です（次回オンライン実行時に自動更新されます）。"

    fallback = "\n".join(f"・{h}" for h in headlines[:3])
    if not api_key:
        return fallback

    prompt = f"""
以下は信頼できる発信者（中島聡氏・ものづくり太郎氏等）とフィジカルAI業界の最新公開トピックです。
投資家の視点で「いまフィジカルAI・テクノロジー領域で注目すべき大きな流れ」を3行の箇条書き（行頭「・」、合計200文字前後）でわかりやすく整理してください。
※挨拶・マークダウン記法は禁止。

{chr(10).join('- ' + h for h in headlines[:12])}
"""
    answer, _model, _err = _call_gemini(prompt, api_key, timeout=25)
    if answer:
        cleaned = [ln.strip() for ln in answer.splitlines() if ln.strip()]
        return "\n".join(cleaned[:4])
    return fallback


def collect_trusted_feed(sources_path=DEFAULT_SOURCES_PATH, fetch_online=True, api_key="", max_per_curator=3):
    """trusted_sources.json に基づき、信頼発信者の最新公開トピックとトレンド要約を収集する。"""
    cfg = load_trusted_sources(sources_path)
    curators_out = []

    for c in cfg.get("curators") or []:
        collected = []
        seen_titles = set()
        if fetch_online:
            for src in c.get("sources") or []:
                for it in _fetch_source_items(src, max_items=max_per_curator):
                    if it["title"] not in seen_titles:
                        seen_titles.add(it["title"])
                        collected.append(it)
                    if len(collected) >= max_per_curator:
                        break
                if len(collected) >= max_per_curator:
                    break
        curators_out.append({
            "id": c.get("id", ""),
            "name": c.get("name", ""),
            "role": c.get("role", ""),
            "items": collected,
        })

    trend_summary = summarize_trusted_trends(curators_out, api_key=api_key) if fetch_online else (
        "オフライン検証モード（本番実行時に公開RSSから自動収集・要約します）。"
    )
    return {
        "curators": curators_out,
        "trend_summary": trend_summary,
    }
