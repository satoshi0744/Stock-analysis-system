# 株価分析システム（Market Cockpit v4）引き継ぎ書 & 開発方針（2026-12-30 最新版）

本書は、株価分析システム本家（`Stock-analysis-system-main`）の現行アーキテクチャ（**シンプル・コックピット版 v4**）、保存済みv2/v3定量検証資産、および今後の拡張方針を新しい開発セッションへ正確に引き継ぐためのドキュメントです。

---

## 1. プロジェクト基本情報 & 現行アーキテクチャ（v4）

* **リポジトリ**: `satoshi0744/Stock-analysis-system`（ブランチ: `main`）
* **ローカルパス**: `d:\workplace\Stock-analysis-system-main`
* **設計思想（v4 への転換背景）**:
  * 10年分の独立Skeptic検証（全22試行：`docs/trials.csv`）の結果、「細かなテクニカル条件を多段に積み上げるほど過剰適合し、納得感もエッジも落ちる」ことが実証された。
  * そこで、安定稼働インフラ（10年CSV蓄積・休場日ガード・無料枠Gemini自動フォールバック・GitHub Actions配信）はそのまま活かしつつ、**「市場の温度計 × セクター4分野 × 信頼できる発信者＆フィジカルAI × 王道チャート4サイン」**へ大胆にシンプル化した。
* **実行トリガー（`.github/workflows/daily_run.yml`）**:
  * GAS等の外部トリガーおよび手動の `workflow_dispatch` に一本化（`concurrency` 多重実行防止付き）。
  * デフォルト実行は **シンプル・コックピット版（v4）**。環境変数 `LEGACY_SCAN_MODE=1`（または `--legacy`）により旧v2/v3スキャンも無傷のまま実行可能。
* **AI分析エンジン（`ai_analyzer.py`）**:
  * Google Generative Language API（v1beta REST / **完全無料枠運用**）。
  * 優先フォールバック順: **`gemini-4-hydrogen` → `gemini-3.8-flash` → `gemini-3.5-flash-lite`**（有料専用モデルは誤課金防止のため除外）。
* **復元・保存タグ（財産アーカイブ）**:
  * **`archive-v3-skeptic-complete`**（コミット `48e15e6`：100銘柄多段スキャン・Skeptic検証基盤・実戦通信簿・Phase 3 Risk Gate 完了時点の永久保存ポイント）
  * `stable-20261228`（v2刷新時点）、`stable-20261007`（旧v1安定時点）
* **抽出済みワークスペーススキル**:
  * `d:\workplace\.agents\skills\quant_strategy_skeptic\SKILL.md`（定量バックテスト設計・未来リーク反証・戦略シンプル化の体系化スキル）

---

## 2. 現行v4 モジュール＆設定ファイル構成

### 外部記憶・設定ファイル（SSOT・ユーザー編集可能）
| ファイル | 役割 |
| :--- | :--- |
| `watchlist.json` | マイ監視銘柄 **9社**（トヨタ自動車、ソニーG、みずほFg、三菱UFJ Fg、東京エレクトロン、NTT、三菱商事、任天堂、ディスコ ※9984/6861/4063除外済み）。ユーザーデータ不可侵。 |
| `physical_ai_watchlist.json` | フィジカルAI注目企業 **6社**（ファナック6954、安川電機6506、ハーモニック・ドライブ6324、ナブテスコ6268、川崎重工7012、村田製作所6981）＋立ち位置メタ情報。 |
| `trusted_sources.json` | 信頼できる発信者・公開ソースリスト（中島聡氏YouTube/ニュース、ものづくり太郎氏YouTube、フィジカルAI業界ニュース）。有料ペイウォール内は自動取得しない境界を厳守。 |
| `tracking_portfolio.json` | 見守りポートフォリオ（ユーザーデータ不可侵・温存）。 |

### v4 コアモジュール
| ファイル | 役割 |
| :--- | :--- |
| `market_pulse.py` | **日米2連市場温度計・先行指標・セクター4分野・情勢見通し・音声台本**。日本株独自温度計（日経200日線乖離・20日騰落・60日騰落・プライム騰落レシオ・日経VI代理ボラティリティの5要素0〜100）＋米国CNN Fear & Greed（ブロック時自動フォールバック）、主要指数・米国先行指標（NVDA/TSLA）、日本株**セクターローテーション4分野（24社・オンライン差分同期＆日付混在防止付き）**、AI情勢見通し、およびブラウザ読み上げ用クリーン日本語台本（東証プライム100社当日王道サイン含む）を生成。 |
| `trusted_curator.py` | `trusted_sources.json` からYouTube公式RSS（`@handle` 動的ID解決対応）・Google News公開RSSを標準ライブラリ完結で安全収集し、AIでフィジカルAIトレンド3行要約を生成。 |
| `simple_analyzer.py` | ①フィジカルAI 6社＋マイ監視 9社の **王道チャート4サイン（200日線上下・中期25×75＆長期50×200 GC/DC・ダブルトップ・ダブルボトム）**＋企業ニュース＋Yahoo!ファイナンス（日本）基本4指標（予想PER・実績PBR・実績ROE・予想配当利回り）＋平易な解説を生成。②**東証プライム主要100銘柄（＋フィジカルAI/監視追加銘柄＝102社）の当日初達成王道サインスキャン**（`scan_daily_classic_signals`：当日初達成のGC/DC・真の初回W底ネック突破/W天井ネック割れのみ抽出、並列3スレッド例外隔離・stale厳格除外・同時点灯判定付き）。 |
| `monthly_feedback.py` | **月次1か月後フィードバック（答え合わせ）**。`public/history/*.json` の `classic_signals` 実配信履歴（直近75日間・重複排除）を一次データとして、20営業日（約1か月）経過後の終値リターン・同期間日経平均比・翌朝始値コスト後（往復0.30%控除）を集計（未来リーク防止・株式分割25%超整合ガード付き）。毎月最初の営業日（`exclude_date` による直前処理日との月替わり判定で `force=true` 再実行時も維持）にメール＆ダッシュボード上部へ自動展開。 |
| `cockpit_generator.py` | 常時ディスプレイ表示対応 **コックピット型ダッシュボード（`public/index.html`）** 生成。日米2連Fear & Greed半円SVGメーター、セクター4分野切替横棒グラフ（1週/1か月/3か月）、NVDA/TSLA先行指標、**Web Speech API 音声ブリーフィング**、**本日の王道サイン達成銘柄（強気/警戒2カラム・6連直リンク・基本4指標）**、**月次フィードバック（月替わり日は上部自動展開・通常日は下部折りたたみ）**、30分自動リロードトグル、王道4サインチャート（`lightweight-charts@4.1.1`）を搭載。 |
| `main.py` | 日次バッチ本体。営業日・休場日ガード（`market_calendar.py`）ののち、デフォルトで v4 コックピットパイプライン（配信前データ完全性ガード `check_cockpit_completeness` 付き）を実行し、ダッシュボード生成・シンプル構成メール配信（月替わり日は件名 `[月次振返り付]` ＋月次振り返り自動挿入）を行う。 |

### 保存・温存されている基盤＆v2/v3財産資産（非破壊）
- **共通基盤**: `market_calendar.py`, `price_store.py`, `ai_analyzer.py`, `news_fetcher.py`, `portfolio_tracker.py`
- **v2/v3定量検証・スキャン財産（削除せず温存）**: `scanner.py`, `risk_reward.py`, `technical_calc.py`, `watcher.py`, `audit_tracker.py`, `report_generator.py`, `skeptic_validator.py`, `docs/trials.csv`, `docs/skeptic_validation_and_v3_plan.md`

---

## 3. 稼働実績と今後の発展ステップ（ロードマップ）

1. **本番稼働済み機能（GitHub Pages 公開中）**:
   - 新規2社（`6324` ハーモニック・ドライブ、`6268` ナブテスコ）の過去10年CSV蓄積完了。
   - 基本4指標（予想PER・実績PBR・実績ROE・予想配当利回り）を米国 `yfinance` から Yahoo!ファイナンス（日本）直接取得へ切替完了（分割ズレ解消・全15社取得確認済み）。
   - 東証プライム等102社の当日初達成王道サインスキャン＆毎月最初の営業日の1か月後自動フィードバックを搭載。
2. **ローカル・リアルタイム対話環境への進化（将来構想）**:
   - 常時ディスプレイ表示に加え、ローカル軽量サーバーでの場中自動更新＋音声対話（ブラウザ音声入力／Gemini Live API 等、無料枠・課金条件は事前確認）へ発展可能。
3. **関連スキルの追随**:
   - `.agents/skills/stock_advisor/SKILL.md` を、v4 コックピットの `report.json`（市場温度計・セクター4分野・フィジカルAI6社・マイ監視9社）も読める形へ必要に応じてアップデートする。

---

## 4. 保守・運用ガイドライン

1. **完全無料枠の維持**: Gemini API は無料枠モデル（`ai_analyzer.py` の `DEFAULT_FREE_MODELS`）のみを使用し、有料APIや有料データ導入時は必ず事前承認を得る。
2. **ユーザーデータ不可侵**: `watchlist.json`, `physical_ai_watchlist.json`, `trusted_sources.json`, `tracking_portfolio.json`, `data/prices/*.csv`, `public/history/*.json` は明示指示なしに削除・初期化しない。
3. **定量検証が必要になった場合**: `quant_strategy_skeptic` スキルおよび保存済みの `skeptic_validator.py`・`docs/trials.csv` を参照し、デフォルト REJECT 基準で検証すること。
