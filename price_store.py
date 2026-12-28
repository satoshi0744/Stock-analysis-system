"""
株価データのローカル永続保存（過去10年分＋日次差分積み重ね）モジュール。

設計方針:
1. 初回（または新規に監視銘柄へ登録された時）に1回だけ、過去10年分（period="10y"）の
   日足データを一括取得して `data/prices/{code}.csv` に保存する。古いデータの切り捨ては行わない。
2. 2回目以降（毎日の定期実行）は、まず Yahoo!ファイナンス（日本）の時系列ページから
   「その日の差分データ（未取得営業日分）」を取得してCSV末尾に積み重ねる。
3. Yahoo!ファイナンス（日本）がアクセス制限・通信エラー・当日行の反映遅延等で
   最新営業日を返せない場合は、自動で予備ソース（yfinance）へフォールバックして補完する。
4. 株式分割・併合などで過去価格が変動した場合は、重複日の終値乖離（1%超）や
   隣接日比ギャップを自動検知して10年分を取り直し、価格の連続性を維持する。
"""
import os
import re
import time
import threading
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests
import yfinance as yf
from bs4 import BeautifulSoup

JST = timezone(timedelta(hours=9))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PRICE_DIR = os.path.join(BASE_DIR, "data", "prices")

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

# 大引け(15:30)後、確定値が出揃う時刻。これより前の「当日」行は取引中・未確定として除外する
MARKET_CLOSE_CONFIRM_HOUR = 15
MARKET_CLOSE_CONFIRM_MINUTE = 45

# 株式分割・併合による未調整価格ギャップ検知しきい値
# 東証の制限値幅（最大約±30%）を超える隣接営業日比（-40%以下 または +80%以上）を分割・併合とみなす
SPLIT_DROP_RATIO = 0.60
SPLIT_JUMP_RATIO = 1.80

# Yahoo!ファイナンス（日本）への負荷抑制および連続ブロック検知（サーキットブレーカー）
YJ_MIN_INTERVAL_SEC = 0.35
YJ_CIRCUIT_OPEN_THRESHOLD = 3

_file_locks = {}
_global_lock = threading.Lock()
_yj_rate_lock = threading.Lock()
_yj_last_req_ts = 0.0
_yj_consecutive_failures = 0
_yj_circuit_open = False

_http_session = requests.Session()
_http_session.headers.update({
    "User-Agent": USER_AGENT,
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
})


def reset_yahoo_japan_circuit():
    """テストや新規セッション用にYahoo!日本サーキットブレーカー状態を初期化する。"""
    global _yj_consecutive_failures, _yj_circuit_open, _yj_last_req_ts
    with _yj_rate_lock:
        _yj_consecutive_failures = 0
        _yj_circuit_open = False
        _yj_last_req_ts = 0.0


def _is_yj_circuit_open():
    with _yj_rate_lock:
        return _yj_circuit_open


def _record_yj_success():
    global _yj_consecutive_failures
    with _yj_rate_lock:
        _yj_consecutive_failures = 0


def _record_yj_failure(reason):
    global _yj_consecutive_failures, _yj_circuit_open
    with _yj_rate_lock:
        _yj_consecutive_failures += 1
        if _yj_consecutive_failures >= YJ_CIRCUIT_OPEN_THRESHOLD and not _yj_circuit_open:
            _yj_circuit_open = True
            print(
                f"⚠️ [price_store] Yahoo!ファイナンス（日本）で連続{_yj_consecutive_failures}回の取得失敗"
                f"（{reason}）。以降は予備ソース（yfinance）へ自動切替します。"
            )


def _wait_yj_rate_limit():
    global _yj_last_req_ts
    with _yj_rate_lock:
        now_ts = time.monotonic()
        elapsed = now_ts - _yj_last_req_ts
        if elapsed < YJ_MIN_INTERVAL_SEC:
            time.sleep(YJ_MIN_INTERVAL_SEC - elapsed)
        _yj_last_req_ts = time.monotonic()


def _get_lock(key):
    with _global_lock:
        if key not in _file_locks:
            _file_locks[key] = threading.Lock()
        return _file_locks[key]


def _safe_filename(code):
    """'^N225' -> 'N225.csv', '7203' -> '7203.csv'"""
    clean = str(code).replace("^", "").replace(".T", "").strip()
    return f"{clean}.csv"


def _csv_path(code):
    os.makedirs(PRICE_DIR, exist_ok=True)
    return os.path.join(PRICE_DIR, _safe_filename(code))


def _confirmed_cutoff_date_str(now=None):
    """現在時刻(JST)において日足が確定している最新カレンダー日付('YYYY-MM-DD')を返す。"""
    now = now or datetime.now(JST)
    confirmed_time = now.replace(
        hour=MARKET_CLOSE_CONFIRM_HOUR,
        minute=MARKET_CLOSE_CONFIRM_MINUTE,
        second=0,
        microsecond=0,
    )
    if now < confirmed_time:
        return (now - timedelta(days=1)).strftime("%Y-%m-%d")
    return now.strftime("%Y-%m-%d")


def _load_cached_df(code):
    path = _csv_path(code)
    if not os.path.exists(path):
        return None
    try:
        df = pd.read_csv(path)
        if df.empty or "Date" not in df.columns:
            return None
        df["Date"] = pd.to_datetime(df["Date"])
        df = df.drop_duplicates(subset=["Date"], keep="last").sort_values("Date")
        df = df.set_index("Date")
        for col in ["Open", "High", "Low", "Close", "Volume"]:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.dropna(subset=["Close"])
        return df
    except Exception:
        return None


def _save_cached_df(code, df):
    """過去データを切り捨てず、全期間（10年分＋日々の積み重ね）を保存する。"""
    if df is None or df.empty:
        return
    path = _csv_path(code)
    out = df[["Open", "High", "Low", "Close", "Volume"]].copy()
    out = out.dropna(subset=["Close"])
    out = out[~out.index.duplicated(keep="last")].sort_index()
    for col in ["Open", "High", "Low", "Close"]:
        out[col] = out[col].round(2)
    out["Volume"] = out["Volume"].fillna(0).astype("int64")
    out_reset = out.reset_index()
    out_reset["Date"] = pd.to_datetime(out_reset["Date"]).dt.strftime("%Y-%m-%d")
    out_reset.to_csv(path, index=False, encoding="utf-8")


def _has_unadjusted_split_gap(df, lookback=60):
    """
    隣接営業日間の終値比から、株式分割・併合による未調整価格ギャップを検知する。
    Yahoo!ファイナンス（日本）の時系列は未調整終値が並ぶため、重複日比較だけでは
    分割当日の急落（例: 1→5分割で-80%）を見逃すケースを確実に捕捉する。
    """
    if df is None or len(df) < 2 or "Close" not in df.columns:
        return False
    target = df["Close"].tail(lookback) if lookback else df["Close"]
    ratios = target / target.shift(1)
    ratios = ratios.dropna()
    if ratios.empty:
        return False
    return bool(((ratios <= SPLIT_DROP_RATIO) | (ratios >= SPLIT_JUMP_RATIO)).any())


def _parse_num(text):
    cleaned = text.strip().replace(",", "")
    if not cleaned or cleaned in ("---", "-", ""):
        return None
    return float(cleaned)


def _fetch_recent_from_yahoo_japan(code, timeout=12, now=None, retries=2):
    """
    Yahoo!ファイナンス（日本）の時系列ページから直近（約20営業日分）の4本値・出来高を取得する。
    負荷抑制のため最小間隔を制御し、連続エラー時はサーキットブレーカーへ通知する。
    """
    is_nikkei = str(code) in ("^N225", "N225", "998407.O")
    yj_code = "998407.O" if is_nikkei else f"{str(code).replace('.T', '')}.T"
    url = f"https://finance.yahoo.co.jp/quote/{yj_code}/history"

    cutoff_date = _confirmed_cutoff_date_str(now)
    last_err = None

    for attempt in range(max(1, retries)):
        _wait_yj_rate_limit()
        try:
            resp = _http_session.get(url, timeout=timeout)
            if resp.status_code in (403, 429):
                last_err = f"HTTP {resp.status_code}"
                _record_yj_failure(last_err)
                raise requests.HTTPError(f"Yahoo!日本アクセス制限 ({last_err}): {url}")
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")

            records = []
            for tr in soup.find_all("tr"):
                cells = tr.find_all(["th", "td"])
                if len(cells) < 5:
                    continue
                date_text = cells[0].get_text().strip()
                m = re.match(r"^(\d{4})/(\d{1,2})/(\d{1,2})$", date_text)
                if not m:
                    continue
                d_str = f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
                if d_str > cutoff_date:
                    continue

                o = _parse_num(cells[1].get_text())
                h = _parse_num(cells[2].get_text())
                l = _parse_num(cells[3].get_text())
                c = _parse_num(cells[4].get_text())
                if None in (o, h, l, c):
                    continue

                if is_nikkei:
                    v = 0.0
                else:
                    v = _parse_num(cells[5].get_text()) if len(cells) >= 6 else 0.0
                    if v is None:
                        v = 0.0

                records.append({
                    "Date": pd.to_datetime(d_str),
                    "Open": o,
                    "High": h,
                    "Low": l,
                    "Close": c,
                    "Volume": v,
                })

            if not records:
                last_err = "時系列テーブル行が0件（HTML構造変化またはブロック画面の可能性）"
                if attempt < retries - 1:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                _record_yj_failure(last_err)
                return pd.DataFrame()

            _record_yj_success()
            df = pd.DataFrame(records).drop_duplicates(subset=["Date"], keep="last").sort_values("Date")
            return df.set_index("Date")
        except requests.HTTPError:
            raise
        except Exception as e:
            last_err = str(e)
            if attempt < retries - 1:
                time.sleep(1.0 * (attempt + 1))
                continue
            _record_yj_failure(last_err)
            raise

    return pd.DataFrame()


def _normalize_yfinance_df(df, cutoff_date):
    """yfinance の DataFrame を JST日付インデックスの標準5列形式へ正規化する。"""
    if df is None or df.empty:
        return pd.DataFrame()
    if isinstance(df.columns, pd.MultiIndex):
        df = df.copy()
        df.columns = [col[0] for col in df.columns]
    df = df.dropna(subset=["Close"]).copy()
    if df.empty:
        return pd.DataFrame()
    if df.index.tz is not None:
        df.index = df.index.tz_convert("Asia/Tokyo").tz_localize(None)
    else:
        df.index = df.index.tz_localize(None)
    df.index = pd.to_datetime(df.index.strftime("%Y-%m-%d"))
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df = df[df.index <= pd.to_datetime(cutoff_date)]
    for col in ["Open", "High", "Low", "Close", "Volume"]:
        if col not in df.columns:
            df[col] = 0.0
    return df[["Open", "High", "Low", "Close", "Volume"]]


def _fetch_recent_from_yfinance(code, period="1mo", now=None, retries=2):
    """
    予備ソース: yfinance から直近（1か月分）の4本値・出来高を取得する。
    Yahoo!ファイナンス（日本）がブロック・エラー・当日未反映の際のフォールバックとして使用する。
    """
    is_nikkei = str(code) in ("^N225", "N225", "998407.O")
    yf_symbol = "^N225" if is_nikkei else f"{str(code).replace('.T', '')}.T"
    cutoff_date = _confirmed_cutoff_date_str(now)

    last_err = None
    for attempt in range(max(1, retries)):
        try:
            ticker = yf.Ticker(yf_symbol)
            raw = ticker.history(period=period)
            df = _normalize_yfinance_df(raw, cutoff_date)
            if not df.empty:
                return df
            last_err = "データが空"
        except Exception as e:
            last_err = str(e)
        if attempt < retries - 1:
            time.sleep(1.0 * (attempt + 1))

    if last_err:
        print(f"⚠️ [price_store] yfinance予備取得失敗 ({yf_symbol}): {last_err}")
    return pd.DataFrame()


def _merge_recent_into_cached(df, recent_df, last_cached_dt, last_cached_str):
    """
    キャッシュ済みDataFrameに直近差分データを安全に統合する。
    戻り値: (merged_df, updated: bool, need_full_rebuild: bool)
    """
    if recent_df is None or recent_df.empty:
        return df, False, False

    # 株式分割・併合チェック①: 重複する最終日の終値が1%以上乖離していたら10年分を再構築
    if last_cached_dt in recent_df.index:
        cached_close = float(df.loc[last_cached_dt, "Close"])
        recent_close = float(recent_df.loc[last_cached_dt, "Close"])
        if cached_close > 0 and abs(cached_close - recent_close) / cached_close > 0.01:
            return df, False, True

    # 20営業日以上の長期ブランクがある場合も再構築
    earliest_recent_str = recent_df.index[0].strftime("%Y-%m-%d")
    if earliest_recent_str > last_cached_str:
        return df, False, True

    new_rows = recent_df[recent_df.index > last_cached_dt]
    if new_rows.empty:
        return df, False, False

    merged = pd.concat([df, new_rows]).sort_index()
    # 株式分割・併合チェック②: 結合後の隣接日比に±40%/-80%級の分割ギャップがあれば再構築
    if _has_unadjusted_split_gap(merged, lookback=max(30, len(new_rows) + 5)):
        return df, False, True

    return merged, True, False


def _fetch_initial_10y(code, period="10y", now=None):
    """
    新規銘柄の初回登録時（または株式分割による再構築時）のみ、過去10年分を一括取得する。
    直近の未反映分があれば Yahoo!ファイナンス（日本）のデータで末尾を補完する。
    """
    is_nikkei = str(code) in ("^N225", "N225")
    yf_symbol = "^N225" if is_nikkei else f"{str(code).replace('.T', '')}.T"
    cutoff_date = _confirmed_cutoff_date_str(now)

    try:
        ticker = yf.Ticker(yf_symbol)
        raw = ticker.history(period=period)
        df = _normalize_yfinance_df(raw, cutoff_date)
    except Exception as e:
        print(f"⚠️ [price_store] 10年分初回取得失敗 ({yf_symbol}): {e}")
        df = pd.DataFrame()

    # 直近分を Yahoo!ファイナンス（日本）で補完（境界に未調整分割ギャップが出る場合はスキップ）
    if not _is_yj_circuit_open():
        try:
            yj_df = _fetch_recent_from_yahoo_japan(code, now=now)
            if not yj_df.empty:
                if df.empty:
                    df = yj_df
                else:
                    new_rows = yj_df[yj_df.index > df.index[-1]]
                    if not new_rows.empty:
                        merged = pd.concat([df, new_rows]).sort_index()
                        if not _has_unadjusted_split_gap(merged, lookback=max(10, len(new_rows) + 5)):
                            df = merged
        except Exception as e:
            print(f"⚠️ [price_store] 初回取得後のYahoo!日本補完スキップ ({code}): {e}")

    return df


def get_stock_df(code, target_date_str=None, now=None):
    """
    銘柄の株価DataFrame（過去10年分＋最新差分）を取得する。
    - ローカルCSVがあれば読み込み、不足している最新日（差分）を Yahoo!ファイナンス（日本）から積み重ねる。
    - Yahoo!ファイナンス（日本）が失敗または対象日未掲載の場合は、自動で yfinance にフォールバックする。
    - ローカルCSVがなければ（新規登録銘柄など）初回のみ過去10年分を取得して保存する。
    """
    lock = _get_lock(_safe_filename(code))
    with lock:
        cutoff_date = _confirmed_cutoff_date_str(now)
        need_until = min(target_date_str, cutoff_date) if target_date_str else cutoff_date

        df = _load_cached_df(code)

        # 1. 初回取得（未保存の新規登録銘柄など）
        if df is None or df.empty:
            df = _fetch_initial_10y(code, period="10y", now=now)
            if not df.empty:
                _save_cached_df(code, df)

        # 2. 2回目以降：ローカル保存済みデータに差分を積み重ねる（Yahoo!日本 → yfinance フォールバック）
        else:
            last_cached_dt = df.index[-1]
            last_cached_str = last_cached_dt.strftime("%Y-%m-%d")
            has_existing_split_gap = _has_unadjusted_split_gap(df, lookback=60)

            if last_cached_str < need_until or has_existing_split_gap:
                need_full_rebuild = has_existing_split_gap
                updated = False
                yj_error = None

                # 2-a. 一次ソース: Yahoo!ファイナンス（日本）
                if not need_full_rebuild and not _is_yj_circuit_open():
                    try:
                        yj_df = _fetch_recent_from_yahoo_japan(code, now=now)
                        df, yj_updated, need_full_rebuild = _merge_recent_into_cached(
                            df, yj_df, last_cached_dt, last_cached_str
                        )
                        if yj_updated:
                            updated = True
                            last_cached_dt = df.index[-1]
                            last_cached_str = last_cached_dt.strftime("%Y-%m-%d")
                    except Exception as e:
                        yj_error = str(e)
                        print(f"⚠️ [price_store] Yahoo!日本取得失敗 ({code}): {yj_error} -> yfinanceへフォールバック")

                # 2-b. 予備ソース: Yahoo!日本が失敗・サーキット開放中・対象日未反映なら yfinance で補完
                if not need_full_rebuild and last_cached_str < need_until:
                    yf_df = _fetch_recent_from_yfinance(code, period="1mo", now=now)
                    df, yf_updated, need_full_rebuild = _merge_recent_into_cached(
                        df, yf_df, last_cached_dt, last_cached_str
                    )
                    if yf_updated:
                        updated = True
                        last_cached_dt = df.index[-1]
                        last_cached_str = last_cached_dt.strftime("%Y-%m-%d")

                # 2-c. 株式分割・長期ブランク検知時は10年分を再構築
                if need_full_rebuild:
                    fresh_df = _fetch_initial_10y(code, period="10y", now=now)
                    if not fresh_df.empty:
                        df = fresh_df
                        updated = True
                        last_cached_str = df.index[-1].strftime("%Y-%m-%d")

                if updated:
                    _save_cached_df(code, df)
                elif target_date_str and last_cached_str < target_date_str:
                    reason_detail = f" / Yahoo!日本エラー: {yj_error}" if yj_error else ""
                    print(
                        f"⚠️ [price_store] {code} の対象日({target_date_str})データを一次・予備ともに取得できず"
                        f"（最新キャッシュ: {last_cached_str}{reason_detail}）"
                    )

        if df is None or df.empty:
            return pd.DataFrame()

        if target_date_str:
            df = df[df.index <= pd.to_datetime(target_date_str)]
        return df.copy()


def summarize_long_term_context(df):
    """
    10年分の時系列データから、AI分析や長期判断に役立つ長期指標（52週高安・5年/10年レンジ位置）を算出する。
    """
    if df is None or len(df) < 250:
        return {}
    latest_close = float(df["Close"].iloc[-1])

    # 1年（約245営業日）
    df_1y = df.tail(245)
    high_1y = float(df_1y["High"].max())
    low_1y = float(df_1y["Low"].min())
    pct_from_1y_high = round((latest_close - high_1y) / high_1y * 100, 1) if high_1y > 0 else 0.0

    # 全保存期間（最大10年）
    years_span = round((df.index[-1] - df.index[0]).days / 365.25, 1)
    high_all = float(df["High"].max())
    low_all = float(df["Low"].min())
    pos_in_all = round((latest_close - low_all) / (high_all - low_all) * 100, 1) if high_all > low_all else 50.0

    return {
        "years_span": years_span,
        "high_1y": int(high_1y),
        "low_1y": int(low_1y),
        "pct_from_1y_high": pct_from_1y_high,
        "high_10y": int(high_all),
        "low_10y": int(low_all),
        "pos_in_10y_range_pct": pos_in_all,
    }
