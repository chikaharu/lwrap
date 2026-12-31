
- 訂正: @を%とする。デフォルトは%。

- %構文: Perlのシギル連想配列。key%value。

- %構文: dev% / fix% / rele% / main%。devとmainは不要、releがmainに相当。

- fix and rele loop。これが技術者の哲学。

- 版: リリース前パッチは1b1形式。完全passしたらbから右を削除してパッチをインクリメント。fixではbを削除できない。fixでb0は完全passの意味。

- b10はテスト10個failの意味。b0完全pass、bNはN個fail。

- リリース前に必ずテスト実行。b0完全passでなければreleでbを削除できない。
