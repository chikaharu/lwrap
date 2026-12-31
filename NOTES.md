# NOTES 作業日誌

## 2026-12-31 issue #4 検出できなかった理由
- 見張りはDiscussions専用cronで、Issuesを見ていなかった。
- リリース直後の外部検証でREADMEのPython参照残りが指摘された。
- 対策: Issuesも巡回対象に入れる。README quick startをilnkへ上書き。

## コミットごと振り返り
- a5c808e v5.0.1 Python除外リリース。README追随漏れがissue化。
- 6afda14 ハーネス枝64個。
- 0d97bf7 未来ランダムフォレスト追加。
- 0334cbd テストハーネスlnk化。
- f453087 Python全削除。入口説明の更新が残差。
- 4d7a01a pair blnk/ilnk。
- 83b7c73 getフォールバック。
- 5820115 put/lsフォールバック。
- fd62660 ライセンス連絡先。
- 2aae5d2 著作権表示。
- 2652c95 クレジット形。
- 30b2176 クレジット必須。
- d2cca77 v4.11.1。
- 49b1e8d v4.10.1 tar 8バイト。
- d256b31 tar 1bit+カウンタ。

- fix: README Python参照を全削除、入口とmusl要件を明記。

- %は@とする。デフォルトブランチは@。
