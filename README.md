# shared-skills (Devin plugin)

組織横断で使う Devin のルールとスキルをまとめたプラグイン。
全セッションに常時適用される共通ルール、状況に応じて読み込まれるトリガー付きルール、手順や知識をまとめたスキルを、一つのパッケージとして配布する。

## 収録内容

### 共通ルール

`AGENTS.md` は全セッションに常時適用される共通ルール。
推測の明記、変更範囲の限定、検証結果と未検証の区別など、作業種別に依存しない短い制約を定める。

### ルール

`rules/<name>.md` はトリガー付きルール。
frontmatter の `description` に合う状況のセッションでのみ本文が読まれる。

| ルール | 読み込まれる状況 |
| --- | --- |
| `cloudflare-cf-cli` | Cloudflare のリソースをコマンドラインで操作するとき、運用を自動化するとき |
| `cloudflare-pages-private-admin` | Cloudflare Pages の公開アプリに非公開の管理ツールを併設するとき |
| `library-license` | 外部ライブラリやパッケージを導入、更新、転用するとき |
| `merge-detected-sleep` | 自分が作成または監視する PR のマージイベントを検知したとき |
| `pre-pr-verification` | PR の作成や更新、レビュー指摘のトリアージ、または複数モジュール実装の統合検証をするとき |
| `region-near-japan` | クラウドリソースのリージョンを選ぶとき |
| `register-to-devin-plugins` | 再利用可能なルールやスキルを作成したとき |
| `scoped-secret-provisioning` | ユーザーにシークレットの登録を依頼するとき |
| `session-phase-split` | 開発フェーズが切り替わるとき、別セッション向けの計画やプロンプトを作成するとき、セッションの作業が長期化したとき |
| `test-conventions` | テストコードの作成や修正、テスト結果の報告をするとき |
| `ui-mock-first` | ユーザー操作を伴う UI の開発やテストをするとき |
| `verify-file-writes` | マルチバイト文字を含むファイルの作成や文書編集のあと |

### スキル

`skills/<name>/SKILL.md` はスキル本体。
呼び出されたときに読まれる手順書や知識。

| スキル | 内容 |
| --- | --- |
| `cf-cli` | Cloudflare 公式 CLI `cf` の実行方法 |
| `chrome-extension-real-input-testing` | MV3 Chrome 拡張の実 UI 検証 — 拡張 reload 後のタブ再読込、ボットウォール下の DOM 検証、isolated world 制約 |
| `cloudflare-access-setup` | Cloudflare Access でサイトを保護する設定手順 |
| `concise-ui-copy` | UI 作成時に冗長なガイド文や不要なセカンダリラベルを排除し、レイアウトで関係を示しつつ必要な制約と影響だけを残す基準と書き換え例 |
| `dev-server-foreground-shell` | Devin VM 上での開発サーバーの起動と維持 |
| `devin-automations` | Devin Automations 運用の org 固有知見 — git 403 の公開経路フォールバック、自己 sleep、lite と net_policy、監査系の型 |
| `devin-review-triage` | Devin Review やレビュー指摘の実物照合と反証確認による 5 区分トリアージ、PR 内再発防止策の引き継ぎ、統合 PR 運用 CLI、Decision 1 一次プリラベル、未解決スレッド整理、Devin Review 状態確認と事後検証の手順 |
| `empirical-code-review` | 変更差分を Read-Only プリフライト CLI、非破壊検証、コード横断追跡と反証確認で精査し、構造化レビューレポートを作成する手順 |
| `github-actions-ci` | GitHub Actions で必須チェックを壊さないジョブスキップ、権限とロック固定、リリース前後検証、定期監査を設計または監査する手順 |
| `japanese-tech-writing` | 日本語技術文書の文章規範と機械検査リンター |
| `output-format-escalation` | 説明や調査の成果物の出力形式の選択(制約付き文章、図、インタラクティブ HTML) |
| `parallel-child-implementation` | 改善群の子セッションへの並列分割と依頼方法 |
| `plugin-authoring` | このリポジトリへのルールやスキルの追加手順 |
| `repo-drift-audit` | 文書やテスト資産とコードの乖離と手順の機械化余地の網羅監査 |
| `requirements-definition` | 要件定義や仕様確定の進め方 |
| `rust-optimization` | Rust コードの計測駆動パフォーマンス最適化、アロケーション削減、ビルド高速化、clippy 厳格化、参照オラクル固定の 2 段階検証ループ手順と補助 CLI |
| `rust-release-distribution` | Rust アプリの安全なリリース配布、Ed25519 署名検証、2 段階鍵ローテーション、フェイルクローズ自己更新、Windows パッケージング罠、リリースランブックの設計手順 |
| `systems-pre-pr-audit` | 常駐システムと複数モジュール境界における有界性、停止順、時間軸、原子性、認可とタイムアウト、非同期テスト同期の PR 前監査 |
| `test-suite-pruning` | 既存テストスイートの不要テスト走査、履歴と仕様の裏取りに基づく削除、重複統合、孤立したテスト補助コード掃除の手順 |
| `user-work-runbook` | ユーザーが手作業で行う運用の手順書作成 |
| `windows-blueprint` | Windows 向け blueprint の作成とデバッグ |
| `windows-cli-pitfalls` | Windows 上のシェル(Git Bash と PowerShell 5.1)でマルチバイト文字、環境変数、引用、バックスラッシュ、gh CLI を扱うときの罠と回避策 |

## 構成

```
.devin-plugin/plugin.json          # プラグインマニフェスト(name が /<plugin>:<skill> の名前空間になる)
AGENTS.md                          # 全セッションに常時適用される共通ルール
LICENSE                            # MIT License
.sloplintignore                    # 文書リントの検査対象から外すパス一覧
docs/                              # 計画書と決定記録(セッションをまたぐ作業の引き継ぎ文書。計画書は先頭に `状態:` 行を持つ)
rules/<name>.md                    # トリガー付きルール(description に合う状況のセッションでのみ本文が読まれる)
skills/<name>/SKILL.md             # スキル本体(手順や知識。呼び出されたときに読まれる)
skills/plugin-authoring/           # このリポジトリ自体の編集手順、作成指針(guidelines.md)、テンプレート、生成スクリプト(scripts/new_entry.py)、構造チェック(scripts/check_plugin.py)
skills/japanese-tech-writing/scripts/    # スロップリンター(slop_lint.py)と回帰テスト
skills/japanese-tech-writing/references/ # 悪い表現の語彙カタログ(slop-catalog.md)とリンター運用手順(slop-lint-usage.md)
skills/repo-drift-audit/child-prompts.md # 監査で子セッションへ渡すプロンプトの定型
.github/workflows/plugin-checks.yml # リンターの回帰テストと文書リント、構造チェックを実行する CI
```

`docs/` の計画書は、見出しの直下に `状態: 進行中` / `状態: 完了` / `状態: 中断` のいずれかの状態行を持つ。
作業が区切りに達したら状態を更新し、完了済みの計画書が現況と矛盾する記述を残さないようにする。
状態行の有無と「進行中だが全項目チェック済み」の矛盾は CI の `check_plugin.py` が検査する。

ルールやスキルをどこに置くか、どの粒度で分けるかの基準は `skills/plugin-authoring/guidelines.md` にまとめている。
新しく追加するときは、スキル `shared-skills:plugin-authoring` の手順に従う。
`rules/register-to-devin-plugins.md` により、セッション中に再利用可能なルールやスキルを作成した Devin はこのリポジトリへの追加 PR を自動で作る。
ルールやスキルの新規追加では `scripts/new_entry.py` が命名検査、テンプレートの複写、収録一覧への行追加、version バンプまでを担う(手順は `skills/plugin-authoring/SKILL.md`)。
PR では CI(`plugin-checks`) がスロップリンター、生成スクリプト、レビュー関連 CLI、Rust 最適化補助 CLI の回帰テスト、全 Markdown への文書リント(`.sloplintignore` 対象を除く `slop_lint.py --strict`、warn で失敗)、`check_plugin.py` による構造チェック(命名、frontmatter、「対象外」の有無、行数、README との同期、plugin.json の version 更新)を実行する。

## インストール / 更新

Devin Web アプリの **Customize → Plugins → Add plugin → From repository** でこのリポジトリを Organization スコープとしてインストールする(要: 組織のプラグイン管理権限)。
インストール後、スキルは組織の全セッションで自動検出されるほか、`/shared-skills:<skill名>` でも呼び出せる。

内容を更新した場合は、このリポジトリに push したうえで Customize のプラグイン設定から再インデックスする。

## ライセンス

[MIT License](LICENSE)。

ただし `skills/japanese-tech-writing/` に含まれるスロップリンターと語彙カタログは、[nanaism/yomiyasu](https://github.com/nanaism/yomiyasu) を基に調整したもので、ライセンス条文は同ディレクトリの `LICENSE-yomiyasu` に同梱している。
