# 設計

research-auto の設計と、Orca CLI を実機で調べた結果です。

## 1. Orca CLI の調査結果（Orca 1.4.290、2026-12-05）

Orca のターミナルの外で動くプログラムから、エージェントに指示を送り、完了を検知し、止められるかを実機で確かめました。
既存の Bot には何も送らず、使い捨てのチャット（Haiku）で試しています。

| やりたいこと | コマンド | 外部から | 確かめた結果 |
|---|---|---|---|
| 指示 | `orca agent send <session> <text> --json` | 使える | ID は `result.receipt.requestId` |
| 完了検知 | `orca agent wait <requestId> --timeout <秒> --json` | 使える | 終了コード 0 で `status: done`、2 で `timed_out`。上限は 600 秒 |
| 状態 | `orca agent show <session> --json` | 使える | `places[0].state` が working / done / blocked / waiting |
| 返答 | `orca agent read <session> --limit <n> --json` | 使える | `entries` に user / assistant のメッセージとツールの呼び出し |
| 停止 | `orca agent send <session> <停止指示> --now` | 使える | 実行中のターンに割り込める。長い出力が途中で止まり、約 1 秒で応答した |
| Bot のチャット | `orca bot chats --bot <名前> --json` | 使える | `home: true` のチャットの `id` |
| メール（`orchestration send`、handoff / question、`--interrupt`） | — | **使えない** | Orca のターミナルの中からしか使えない（`no_active_sender_terminal`） |
| Worktree でエージェントを起動 | `orca agent launch --agent <id> --worktree id:<Worktree の ID> --surface chat --json` | 使える | `result.outcome.kind` が `structured` のとき `sessionId`。そのチャットに send / wait / read / `--now` が効く |
| Worktree の ID | `orca worktree show --worktree path:<path> --json` | 使える | `result.worktree.id`（`<repo-id>::<path>`）。Orca に登録したリポジトリなら、外で作った Worktree も見つかる |

制約と注意:

- **強制終了の手段がない。** チャットを閉じたりプロセスを止めたりする CLI はなく、停止は `--now` の割り込みに頼る。止まったことを確認できない場合は正常停止と分けて扱う（5 章）。
- 長いシェルコマンドの途中の割り込み: Worktree で起動した Codex に `sleep 600` を実行させ、`--now` で停止指示を送ると、約 45 秒で Ctrl+C で止めて報告した（[connection_check.toml](../examples/orca-worktree/connection_check.toml) での接続確認）。Claude のエージェントでは確かめていない。
- **Bot は自分のフォルダ（`~/.orca/bots/<名前>`）で動く。** Worker には毎回 Worktree の絶対パスを渡す。Codex の Bot はフォルダの外に書き込めない可能性があり、Bot を作る段階で確かめる必要がある。
- `--worktree path:` は同じパスに複数のワークスペースがあると曖昧になる。起動には `id:<repo-id>::<path>` を使う。
- Orca は外で作った Worktree をサイドバーにも `orca worktree list` にも出さない（リポジトリの設定 `externalWorktreeVisibility: hide`）。それでも `orca worktree show --worktree path:` では見つかるので、設定は変えずに使う（2026-12-05 に確認）。
- blocked / waiting は人の操作待ち（権限の確認など）。
- **AI の利用上限**（Orca 1.4.290、Codex 0.167 で 2026-12-06 に確認）: 上限で止まると、`orca agent wait` は `status: done`、`outcome: failure` を返す。CLI からは上限で止まったことも、戻る時刻も分からない。
  上限が戻ると、Orca が同じチャットに「Continue where you left off. …」を自動で送り、続きを始める（設定で有効なとき。1 つの作業につき 5 回まで。チャットを止めると取り消される）。
  Codex の記録（`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`）には、`task_complete` の `error.codex_error_info: usage_limit_exceeded` と、`token_count.rate_limits` の `used_percent` と `resets_at`（戻る時刻）が残る。
- `orca agent read --limit` の上限は 100。

## 2. 構成

```
src/research_automation/
  cli.py            start / stop / status / resume / finalize / direct / digest / conclude と、バックグラウンドの起動（研究ループ、確定のジョブ）、Worktree の準備
  launchd.py        研究ループを launchd のジョブとして起動する（macOS）
  controller.py     研究ループ、停止、後処理、落ちた後の取り込み
  config.py         設定（TOML）。文字列の ${NAME} を環境変数と .env の値に置き換える
  envfile.py        利用者ごとの値（.env）の読み込み
  state.py          実行時の状態（state.json、原子的に書き換える）
  lock.py           二重起動の防止（flock）
  gitops.py         Git の操作と push の制限（push と merge の関数は持たない）
  research_log.py   研究ブランチの research-log/<名前>/（記録、研究の状況のファイル、この研究の確定版）
  prompts.py        指示の組み立てと Manager の返答の解釈
  prompts/*.md      指示の雛形（研究に依存しない）
  report.py         停止時のまとめ（AI を使わず記録から組み立てる）
  agents/
    base.py         AI との接続のインターフェース
    mock.py         Mock Manager / Mock Worker（Worker は別プロセス）
    orca.py         Orca のチャットエージェント（Bot のチャット、または Worktree で起動したチャット）
    codex_log.py    Codex の記録から、ターンが利用上限で止まったかと戻る時刻を読む
    claude_log.py   Claude Code の記録から、同じことを読む
```

AI との接続は次の操作だけです。Controller は相手が Mock か Orca かを区別しません。

```python
class Agent:
    def start_turn(self, prompt) -> str                # 指示を送り、ターン ID を返す
    def wait_turn(self, turn_id, timeout_s) -> TurnState  # RUNNING / DONE / NEEDS_HUMAN / LIMITED / FAILED / UNKNOWN
    def read_reply(self, turn_id) -> str
    def interrupt(self, turn_id, message) -> None
    def continue_turn(self, turn_id, message) -> str   # 利用上限で止まったターンに続きを指示する（3.6）
```

ターン ID は状態に保存するので、Controller が落ちて別のプロセスで再開しても、同じタスクの状態を確かめられます。

## 3. 研究ループ

1 サイクル:

1. Stop の指示と Git の安全を確かめる。
2. Manager に、研究目的、確定版の一覧（パスと日付だけ）、研究の状況のファイル（`research-log/<名前>/STATUS.md`）の中身、これまでの経過、直前の Worker の報告と変更の概要を渡す。報告は、タスクが終わったときは最後のメッセージだけにする（途中経過を除く。短すぎるときは全体）。変更の概要は 20 行を超えたら、同じフォルダの同じ種類のファイル（3 つ以上）を 1 行にまとめる。Manager は研究の状況のファイルを書き換え、評価と次のタスクを JSON で返す。読めなければ 1 回だけ書き直させる。research-auto は研究の状況のファイルだけをコミットする（下の 3.7）。
3. Worker にタスクを渡し、`poll_interval_s` ずつ完了を待つ。その合間に Stop の指示を確かめる。
4. Git の安全をもう一度確かめ、書き換えてはいけないファイル（確定版と研究の状況）が書き換えられていたら HEAD に戻してから、変更と journal をコミットする。`max_file_size_mb` を超えるファイルはコミットせず記録する。

確定の予約（`research-auto conclude`、`stop --conclude`）があれば、4 の後、次の 1 の Manager の判断の前に、Manager に確定版を書かせる（下の 3.8）。

Manager が研究の終了を提案しても（`"action": "stop"` など）止めず、ログと journal に記録するだけです。
利用者が `research-auto direct` で伝えた方針は、次に Manager がタスクを決めるときに渡します（下の 3.2）。
指示の先頭には `<!-- research-auto session=... cycle=... role=... kind=... turn=... -->` を付けます。返答の取り出しと Mock が使います。

### 3.1 Manager と Worker を研究用 Worktree で起動する（examples/orca-worktree の構成）

Manager と Worker は Bot にせず、研究用 Worktree の中で動く Orca のエージェントにできます（設定 `launch = "codex"` など）。
[examples/orca-worktree/config.toml](../examples/orca-worktree/config.toml) では両方をそうします（どのエージェントとモデルを使うかは .env の `RA_MANAGER_*`、`RA_WORKER_*`）。
Manager を Bot にしない理由は、経過は Controller が毎回渡すので研究をまたいだ記憶が要らないこと、
Bot のフォルダの外にある Worktree を読む許可が要らないこと、研究ごとに専用のチャットになり返答の取り出しが確実なことです。
Bot は自分のフォルダ（`~/.orca/bots/<名前>`）で動くので Worktree に書けるか分かりませんが、
Worktree で起動したエージェントはそこが作業場所になり、研究対象のリポジトリの文脈（コード、既存の結果）をそのまま使えます。

- Start のとき、Worktree を作って準備した後に `orca agent launch --surface chat` で起動し、チャットの ID を状態（`agent_sessions`）に保存する。チャットの名前は `research-auto <名前> Manager` / `Worker`。
- Resume のとき、前のチャットが残っていれば使い続け、なければ起動し直す。
- 指示、完了検知、停止は Bot のときと同じ `orca agent send / wait / read / --now`。Controller が直接止めて、止まったことを自分で確かめる。
- チャットとして起動できなかった（ターミナルになった）ときは Start を失敗にする。ターミナルで動くエージェントに send / wait / `--now` が同じように効くかは確かめていないため。

Manager から Orca の Orchestration で作業エージェントに指示する形も考えましたが、採りませんでした。
Controller から作業エージェントが見えなくなり、停止を Manager の申告に頼ることになる、作業の間ずっと Manager のターンが開いたままになる、
サイクルの区切り（コミットの単位）が分からなくなる、の 3 点が理由です。

### 3.2 利用者からの方針の指示

`research-auto direct <名前> <方針>` は、方針をセッションのフォルダの `directions.jsonl` に追記するだけです（ループが動いていても止まっていても使えます）。
ループは Manager に次のタスクを決めさせる前に、まだ伝えていない方針を journal に記録し（サイクルのコミットに入る）、
Manager への依頼の「利用者からの方針の指示」に、これまでの方針をすべて並べ、新しいものに【新規】を付けて渡します。
Manager の雛形には、方針に研究目的と同じように従うよう書いてあります。

### 3.3 外部 API の使用と、Manager から利用者への相談

外部の API（OpenAI などの LLM の API、ほかのマシンの推論サーバーなど、ネットワーク越しにサービスを呼ぶもの）は、利用者の許可がなければ使いません。
公開されているモデル、データセット、パッケージのダウンロードは許可の対象外です。

- 許可は、研究目的か方針の指示（`research-auto direct`）で利用者が与えます。
- Manager は、許可された範囲でだけ API を使うタスクを出し、そのときは指示に「利用者が許可した API と範囲」を書きます。
- Worker は、指示にそう書かれていない API を使いません。指示にない限り、API キーや `.env` を探したり Worktree の外からコピーしたりもしません。
- Manager が許可のない API を使いたいときは、API なしでできるタスクを選び、返答の JSON の `request_to_user` に、どの API を何のためにどのくらい使いたいかを書きます。
  研究は止めずに続け、相談は journal のサイクルの記録、`status`、停止時のまとめに出ます。

これはプロンプトでの決まりで、仕組みで止めるものではありません。仕組みの面では、setup.sh が `.env` を Worktree に複製しないことで、うっかり使うことを防いでいます。

### 3.4 ディスクの空き容量

モデルやデータセットのダウンロードは自由ですが、空き容量に限りがあるので、使い終わったものは消しながら進めます。

- Manager と Worker への指示に、いまの空き容量（研究用 Worktree のディスク）を毎回書きます。
- Worker は、使い終わったダウンロードや途中の生成物をタスクの終わりまでに消し、残したものとその大きさを報告します。消してよいのは、研究を始めた日時より後に自分がダウンロードしたり作ったりしたものだけです。Hugging Face のキャッシュは利用者の普段の作業と共有なので、前からあるものは消しません。
- Worktree の準備の仕方による注意（データが APFS のクローンなので、消しても空き容量はほとんど増えない、など）は、.env の `RA_WORKER_DATA_NOTE` で Worker への指示に足せます。
- 設定の `warn_free_gb` を下回ると、指示に【注意】を付けて片付けを優先させます。
- `min_free_gb` を下回ると、Controller が実行中のタスクを止めて研究を止めます（異常停止）。待っている間（30 秒ごと）にも確かめます。下回っている間は start も resume もしません。

examples/orca-worktree の設定は `min_free_gb = 20`、`warn_free_gb = 40` です（既定は 10 と 30）。

### 3.5 研究用 Worktree の準備（setup_command）

新しい Worktree は origin/main から作るので、git に入っていないデータや仮想環境がありません。
設定の `setup_command` を Worktree を作った直後（Resume で作り直したときも）にその中で実行します。
環境変数 `RA_SOURCE_REPO`（元のチェックアウト）、`RA_WORKTREE`、`RA_SESSION` を渡します。
準備のコマンドが失敗したり、git で管理するファイルを変えたりしたら Start を失敗にし、作ったばかりの Worktree とブランチを消します。

例は [examples/orca-worktree/setup.sh](../examples/orca-worktree/setup.sh) です（macOS の APFS 用）。research-auto が読んだ .env の値も環境変数で渡ります。

- git に入っていないもの（データや生成物）を APFS のクローン（`cp -c`）で複製する。数十 GB でも 1 分ほどで終わり、空き容量はほとんど減らない。Worktree で書き換えても元のファイルは変わらない。
- 複製した仮想環境の中で元のチェックアウトを指すパス（`bin/` のスクリプトの 1 行目など）を Worktree に書き換える。書き換えないと `bin/pip` が元の仮想環境を変えてしまう。
- .env の `RA_SETUP_UV_PROJECTS` に書いたフォルダの `.venv` は複製せず `uv sync --frozen` で作り直す。`.env`（API キー）、キャッシュ、`.claude`、`RA_SETUP_EXCLUDE` に書いたフォルダは複製しない。

### 3.6 AI の利用上限

実際の研究で、Worker（Codex）が 5 時間の利用上限に約 1.5 時間で達し、約 2 時間後に Orca の自動の続きで作業を終えたことがある。
上限で止まったターンを失敗として扱うと、サイクルを捨てることになるので、上限が戻るまで待ちます。

- `orca agent wait` が失敗を返したら、AI 自身の記録を読み、利用上限で止まったかと、戻る時刻を調べる（`TurnStatus.LIMITED`）。
  - Codex（`launch = "codex"`）: `~/.codex/sessions/**/rollout-*.jsonl`（`codex_log.py`）。
  - Claude（`launch = "claude"`）: `~/.claude/projects/<Worktree のパスの英数字以外を - にしたもの>/<セッション>.jsonl`（`claude_log.py`）。
    Claude Code 2.1.322 は、利用上限で `error: "rate_limit"`、`apiError: "usage_limit_reached"` の assistant の行を書き、
    `apiErrorParams.rate_limit_info.resetsAt` に戻る時刻（UNIX 秒）を入れる（実物の記録はまだ見ていない。Claude Code の中身から読み取った）。
    Claude Code は上限が戻るまでターンを終えずに待つことがあるので、Claude はターンが実行中でも、記録の最後が利用上限のエラーなら LIMITED にする。
  - 使う記録は設定の `usage_log`（`"codex"`、`"claude"`、`"none"`）で変えられる。既定は `launch` で決まる。
- 失敗の後に Orca が自動で送った続き（research-auto の見出しのない利用者のメッセージ）は、同じターンの続きとして扱う。続きが終わればターンは完了で、返答は続きの分まで含める。
- 上限で待っている時間は、タスクの上限時間（`task_timeout_s`）に数えない。待っている間も Stop は効く（止まっているので、停止を確認できたものとして成果を確定する）。
- 戻る時刻から `usage_limit_grace_s`（既定 15 分）たっても続きが始まらなければ（Orca の自動の続きが無効、回数の上限、チャットが寝ているなど）、research-auto が `continue.md` で続きを指示する。その後も始まらなければ、同じ間隔で指示し直す。
  戻る時刻が記録から分からないときは、`usage_limit_retry_s`（既定 1 時間）ごとに続きを指示する。
- `usage_limit_max_wait_s`（既定 12 時間）待っても再開しなければ、異常停止にして、戻る時刻をまとめに書く。
- `status` に「利用上限: 戻る見込み …」と出る。Worker には、長いコマンドをバックグラウンドで動かしたら見届けてから報告すること、続きが届いたら止まった処理を確かめることを指示してある。

### 3.7 研究の状況のファイルと確定版、研究ごとの記録のフォルダ

研究が長くなると、Manager に渡す経過（直近 `history_cycles` 件。評価は 300 字まで。報告は、次のサイクルの評価がないサイクルにだけ、終わりの 300 字）だけでは、前に分かったことや決めたことが見えなくなる。
チャットの記憶も、会話の圧縮やチャットの作り直しで消える。そこで、研究の状況を 1 つのファイルにまとめ、引き継ぎの中心にする。

- **研究の状況のファイル**（`status_file`、既定 `research-log/{name}/STATUS.md`。`{name}` はセッション名に置き換える）: 研究ごとに 1 つ。Manager が毎サイクル、評価を書く前に直接書き換える（節は 研究の目的 / 今の到達点 / 今の主張と根拠 / 確かめられたこと / 否定されたこと・条件つきになったこと / 決めたこと / 未解決の問いとリスク / 次の計画 / 成果物の場所 / 更新の記録）。
  Manager の指示（`manager.md`）の「守ること」は、書き換えてよいのはこのファイルだけ、に変わる。中身は `status_max_chars`（既定 15,000 字）まで指示に入れ、超えた分は Manager がファイルを読む。長さの目安はその 3 分の 2（既定 10,000 字）。同じ数値は 3 節にだけ書き、照合の細部、事前登録の一覧、ファイルの一覧は書かずに、実験の README や journal のパスにする（毎サイクル指示に入るので、長いと Manager の会話がすぐ圧縮される）。
  research-auto は Manager のターンの後、このファイルの変更だけを `git commit --only` でコミットする。Manager がほかのファイルを変えていたら、journal の `manager_other_changes` に残す（戻しはしない）。
  変更をすぐコミットするので、サイクルの終わりにこのファイルが HEAD と違えば、Manager のターンの外（Worker など）で書き換えられたもの。そのときは HEAD に戻して `restored_files` に残す。
  Stop で Manager を途中で止めたときの書きかけも、成果の確定（WIP コミット）の前に HEAD に戻す。
  `{name}` のない決まったパス（`RESEARCH_STATUS.md`、`docs/STATUS.md` など）も使える。`research-log/` の中に置くときは `research-log/{name}/` の中だけにする（`objective.md`、`session.json`、`journal.jsonl`、`reports/` は使えない）。
- **この研究の確定版**（`conclusions_file`、既定 `research-log/{name}/CONCLUSIONS.md`）: 利用者が確定を頼んだとき（3.8）にだけ Manager が書く。
  普段のサイクルでは、確定の外で書き換えられていたら HEAD に戻し、HEAD になければ消して、`restored_files` に残す（Manager も Worker も作ってはいけない）。
  確定版に移した内容は、研究の状況のファイルには 1 行とパス（「確定版の 3 節を参照」）だけを残す。研究の状況のファイルに書くのは、まだ確定していないことと次の計画になる。
- **確定版のファイル**（`frozen_files`、既定 `["RESEARCH_SUMMARY.md", "research-log/*/CONCLUSIONS.md"]`）: 確定した研究のまとめ。パターンを使える（`fnmatch`。Worktree からの相対パスに当てる）。
  HEAD にあるファイルと、Worktree で変わったファイルのうちパターンに当たるものを、サイクルのコミット、落ちた後の取り込み、停止の WIP コミットの前に、HEAD と違えば HEAD に戻す（HEAD にない新しいファイルは消さない。消すのはこの研究の確定版だけ）。
  research-auto の記録（`research-log/<名前>/journal.jsonl` など）や研究の状況のファイルに当たるパターンは、設定を読むときに断る。
- Manager への指示には「確定版の一覧」として、この研究の確定版（あれば先頭に置き、次のタスクを決める前に必ず読むと書く）と、ほかの確定版のパスと最後のコミットの日付（`git log -1 --format=%cs`）だけを載せる。中身は長いので載せない。
  ほかの確定版は、必要に応じて読んで研究の土台にし、書き換えない。新しい結果が確定版と食い違ったら、研究の状況のファイルの「否定されたこと、条件つきになったこと」に、どの確定版のどの節と食い違うかを書く。
- Worker への指示（`file_rules`）には、`research-log/` の中、研究の状況のファイル、確定版のファイルを書き換えないこと、この研究の確定版を作らないことを書く。
- 研究ブランチを main にマージすると、`research-log/<名前>/` の `STATUS.md` と `CONCLUSIONS.md` も main に入る。研究ごとにフォルダが違うので、2 つの研究を順にマージしてもぶつからない。
  次に main から始めた研究には、マージした研究の `CONCLUSIONS.md` が確定版として見える。

研究の状況のファイルを研究ごとに分けた理由: 前の版は一番上の `RESEARCH_STATUS.md` 1 つを、main から始めたすべての研究が書き換えていた。
そのため、ファイルが際限なく長くなり（1 つの研究で 5,152 字から 35,123 字になった）、2 つの研究を並べて回すと、マージでぶつかる。

前の版からの移り方:

- 前の版で始めた研究（保存した設定に `conclusions_file` がない）を resume すると（`--config` を付けないとき）、研究の状況のファイルが前の既定（`RESEARCH_STATUS.md`）なら `research-log/<名前>/STATUS.md` に、確定版が前の既定（`["RESEARCH_SUMMARY.md"]`）なら今の既定に切り替える（`config.upgrade_stored`）。止まっている研究の conclude も同じ。利用者が設定で変えていた値は、そのまま使う。
- 新しい研究の状況のファイルはまだないので、Manager が研究目的、これまでの経過、journal、成果物から作り直す（指示に、ファイルがなければそうするよう書いてある）。一番上に前の `RESEARCH_STATUS.md` があれば、材料にしてよいが書き換えないよう、指示に書く。
- 前の `RESEARCH_STATUS.md` は消さない。
- 前の版で起動して動いているループは、確定の予約を知らない（知らない種類の Stop はすぐに止める指示として扱う）。そのため、conclude と stop --conclude は断り、止めてから使うよう伝える。

研究の記録は `research-log/<名前>/` に置く。前の版の `research-log/` 直下の置き方では、研究ブランチを main にマージした後に main から始めた研究が、前の研究の journal を自分の経過として読んでしまい（`init` は journal を消さない）、2 つの研究を順にマージすると記録がぶつかっていた。
前の版の記録は、resume のときに `migrate_legacy` が `git mv` で移してコミットする。移すまでの間、`status` と `digest` は前の版の場所を読む（`session.json` の名前が一致するときだけ）。
ブランチだけからの再開（`rebuild_state`）は、新しい場所、前の版の場所の順に `session.json` を探す。start は、起点にすでに `research-log/<名前>/` があれば（同じ名前の研究がマージ済み）断る。

### 3.8 ここまでを確定する（conclude）

利用者が「ここまでを確定して」と頼んだときに、Manager にこの研究の確定版（`conclusions_file`）を書かせ、研究ブランチにコミットする（main には入れない）。

| コマンド | 研究中 | 止まっているとき |
|---|---|---|
| `research-auto conclude <名前>` | 予約。今のサイクルが終わってコミットした後、次の Manager の判断の前に確定し、研究を続ける | 確定だけをするジョブを起動して、すぐに戻る。セッションは止まったまま |
| `research-auto stop <名前> --conclude` | 予約。今のサイクルの後に確定し、正常停止する（`--after-task`、`--summary` とは一緒に使えない） | 何もしない（conclude を案内する） |

- 予約は `~/.research-automation/sessions/<名前>/conclude.request` に置く（stop --conclude は `stop.request` の mode `conclude`）。ループはサイクルの切れ目で確かめる。
  予約の後に `stop <名前>` を実行すると、すぐに止める指示に変わり、確定の予約は取り消す。`--after-task` か `--summary` の予約と重なったときは、確定してから止める。
- 確定のステップでは、普段と同じ Manager のチャットに `prompts/conclude.md` を送る（止まっているセッションで、Worktree で起動する設定なら、前のチャットが残っていれば使い、なければ起動する）。Manager への指示:
  - 確定版を次の節で書くか、更新する。1〜7 節の番号は研究の状況のファイルの 1〜7 節と同じにし、内容を移すときは同じ番号の節に移す（「5 節」「2 節の 6」などの参照が食い違わないように）。
    1 研究目的（要約） / 2 結論（3〜7 点） / 3 主張と根拠（数値、条件、根拠のファイルのパス） / 4 確かめられたこと / 5 否定されたこと、条件つきになったこと / 6 決めたこと / 7 残った問い（次にやるとよいことを含む） / 8 成果物の場所 / 9 確定の記録（新しいものを上に。前の行は消さない）。冒頭に最終更新の日時と「Manager（<名前>、サイクル N）」。
  - 記録で確かめられたことだけを確定する。数値は根拠のファイルのとおりに書き、パスを添える。前に確定した項目は消さず、覆ったら 5 節に、いつ、どの結果で覆ったかを書いて移す。
  - その後、研究の状況のファイルを整理する。確定版に移した内容は 1 行とパスだけにし、確定していないことと次の計画を残す。すべてを確定したら、見出しの行、「この研究は、サイクル N までを確定しました。…」、確定していないこと（なし）、次の計画（なし）だけにする。
  - 書いてよいのはこの 2 つのファイルだけ。実験、ダウンロード、git の操作はしない。返答は、何を確定したかの短い報告（3〜5 点、JSON なし）。
- research-auto は、確定版と研究の状況のファイルだけを `git commit --only` でコミットする（「[research-auto] <名前>: 確定（サイクル N まで）」）。
  その後、journal に `type: "conclude"` の記録（時刻、サイクル、`via`、Manager の報告（ほかの報告と同じく 2 万字まで）、変わったファイル、成功か失敗か、戻したファイル、Manager がほかに変えたファイル）を足し、journal だけを別にコミットする（「確定の記録（サイクル N まで）」）。
  - 確定版が書き換えられていなければ、失敗として記録し、確定のコミットはしない。研究の状況のファイルと確定版の書きかけは HEAD に戻す。ターンが失敗したときや時間切れのときも同じ。
  - Manager がほかに変えたファイルは、記録するだけで戻さない（普段の Manager のターンの `manager_other_changes` と同じ）。ほかの確定版（`RESEARCH_SUMMARY.md` など）は元に戻す。
  - 続けての失敗には数えない。
- すぐに止める Stop が来たら、確定のターンにも割り込む。書きかけは成果の確定の前に元に戻し、残っていた予約は取り消す（journal の停止の記録に `conclude_dropped`、停止時のまとめにも出る）。
- 断る場合: Controller が落ちている（先に resume）、停止を確認できていない（先に finalize）、もう予約がある、確定の途中、停止の処理中、まだ終わったサイクルがない（止まっているとき）、前の版で起動したループ、設定の `conclusions_file` か `status_file` が空。
- 止まっているセッションの確定のジョブ（内部のコマンド `_conclude`）は、start / resume と同じ起動方法（macOS では launchd。`caffeinate` も張る）で起動し、ロックを取って動く。その間、resume と finalize は断る。状態は止まったまま（`stopped` / `failed`）で、`concluding` に確定の途中であることを残す。
  ジョブが落ちて記録が残らなかったときは、次の conclude か resume で Manager のターンを確かめ、終わっていれば返答を取り込み（確定版をコミットするか、失敗として記録する）、まだ動いていれば断る。
  研究ループが確定のターンの途中で落ちたときも、resume で同じように取り込むか、引き継いで待つ。
- 確定の後も resume できる。次の Manager の指示の「確定版の一覧」の先頭に、この研究の確定版が「必ず読む」として載る。これまでの経過にも「サイクル N までを確定版にまとめました」と出る。
- `status`（`--json` では `conclude_requested`、`concluding`、`last_conclude`、`conclusions_path`、`conclude_interrupted`）、`digest`、停止時のまとめに、予約、確定の途中、前回の確定（日時、サイクル、場所）が出る。digest は確定（失敗も含む）を新しい進みとして数える。

`stop --summary`（Worker が、ここまでの経過を読み物としてまとめる）とは別のものです。確定版は、研究の状況のファイルから確定したことを移した、引き継ぎと採用のための文書で、Manager が書きます。

## 4. 停止

`stop` は `stop.request` を置くだけです。Stop には 3 種類あります（2026-12-06 に追加）。

| コマンド | いつ止めるか |
|---|---|
| `stop <名前>` | すぐ。実行中のタスクに停止を指示する（下の手順） |
| `stop <名前> --after-task` | 今のサイクルが終わってから。実行中のタスクには割り込まない。Manager が次のタスクを決めている途中なら、そのタスクを Worker が終えるまで待つ |
| `stop <名前> --summary` | 今のサイクルの後に、成果のまとめを書くサイクルを 1 つ足してから |
| `stop <名前> --conclude` | 今のサイクルの後に、Manager に確定版を書かせてコミットしてから（3.8） |

- 予約（`--after-task`、`--summary`、`--conclude`）の後に `stop <名前>` を実行すると、すぐに止める指示に変わる。すぐに止める指示は、後から予約に戻せない。
- `--summary` のまとめのサイクルでは、Manager を通さず、決まった指示（`prompts/summary.md`）を Worker に送る。Worker は新しい実験をせず、
  記録（`research-log/<名前>/`）と研究の状況のファイル、成果物を読み直して、`research-log/<名前>/reports/<日時>-summary.md` にまとめを書く（書いてよいのはこの 1 ファイルだけ）。
  まとめのサイクルは journal に `kind: "summary"` で記録し、失敗しても続けての失敗には数えない。
  Manager に渡す直前の報告は、研究のタスクの報告のままにする（再開したとき、Manager が研究の続きを評価できるように）。
  停止時のまとめと `status` に、まとめのファイルの場所が出る。
- 予約はサイクルの切れ目で確かめるので、止まるまで最大でタスクの上限時間（3 時間）と、まとめのタスクの時間がかかる。

すぐに止める Stop では、ループはそれに気づくと次の順で処理します。

1. 新しいタスクを始めない。
2. 実行中のタスクに停止の指示を送り、`stop_grace_s` の間に止まったことを確かめる。
3. 止まったら成果を確定する: 中断時点の作業を WIP としてコミットし、まとめを `research-log/<名前>/reports/` に書いてコミットする。状態は `stopped`。
   まとめの「中断時の報告」には、タスクへの返答に続けて、停止指示への返答（何をどこまでやって止めたか）を【停止指示への返答】として載せる。
4. 止まったことを確認できなければ、成果を確定しない（5 章）。

SIGTERM と Ctrl-C も Stop と同じに扱います。

## 4.1 毎朝の定期報告（digest）

毎朝決まった時刻に、ResearchBot が前日からの進みを報告する使い方を想定している。新しい進みがないときは報告しない。

- `research-auto digest [<名前>]` は、前回の報告の後に journal に増えた分（終わったサイクルのタスク、結果、Worker の報告、
  次のサイクルの Manager の評価、利用者への相談、開始・停止・再開）と、今の状態を Markdown で出す。
  前回報告したサイクルへの Manager の評価は、次のサイクルで書かれるので、それも添える。
- どこまで報告したか（journal の行数）は `~/.research-automation/sessions/<名前>/digest.json` に覚える。`--peek` は覚えない。
- 注意が要る状態（Controller が落ちている、停止を確認できていない、人の操作待ち、異常停止）は、前回の報告と違うときだけ新しい進みとして数える。
- `--check` は、新しい進みがあれば 0、なければ 1 を返す（何も覚えない）。
- Orca の automation（例: 毎朝 7:00）で、`research-auto digest --check` を precheck にして ResearchBot を起こす。
  precheck が 1 を返した日は Bot を動かさない。Mac が眠っていて逃した回は、12 時間以内なら 1 回だけ動く。
  Bot は SOUL.md の「毎朝の定期報告」に沿って `research-auto digest` を 1 回実行し、要点をチャットに書く。

## 5. 止まったことを確認できない場合

状態を `stop_unconfirmed` にし、成果の確定（コミットとまとめ）も Resume もしません。タスクがまだファイルを書き換えている可能性があるからです。
記録は研究ブランチの外（`~/.research-automation/sessions/<名前>/stop_unconfirmed.md`）に残します。

抜け方は `finalize` だけです。

- `research-auto finalize <名前>`: タスクの状態を確かめ直し、止まっていれば成果を確定する（`stopped` / `failed`）。動いていれば何もしない。
- `research-auto finalize <名前> --confirmed`: 自動で確かめられないとき、利用者が止まったことを確かめたうえで使う。

`stop_unconfirmed` になるのは、Stop や上限時間の超過で止めようとして確認できなかったとき、AI と接続できず状態が分からないとき、Controller が落ちていた間のタスクの状態を Resume の時点で確かめられないときです。
Resume の時点でタスクがまだ動いているときは、`stop_unconfirmed` にせず、新しいループが引き継いで待ちます（8 章）。

## 6. 異常停止

止まることを確かめたうえで成果を確定し、状態を `failed` にします（理由はまとめと status に出ます）。

- Manager か Worker が `max_consecutive_failures` 回続けて失敗した
- AI の状態を、`agent_retries` 回試しても取得できない
- Git の安全確認に引っかかった
- コミットに失敗した、想定外の例外が起きた

Git の安全確認に引っかかったときは、研究ブランチにはコミットせず、まとめを `~/.research-automation/sessions/<名前>/` に置きます。

## 7. Git の安全策

- Controller は push と merge をしない（その関数を持たない）。研究ブランチは追従先なし（`--no-track`）で作る。
- **研究用の Worktree でだけ push を失敗させる。** `extensions.worktreeConfig` を有効にし、その Worktree の `config.worktree` に次を書く。
  - 各リモートの `pushurl` を無効な URL（`push-disabled-by-research-automation://blocked`）にする。
  - `url.<無効な URL>.pushInsteadOf` に、リモートの URL と `https://`、`ssh://`、`git@`、`/` などの接頭辞を登録する（URL を直接指定した push も塞ぐ）。
  - 元の設定に `pushurl` があると Worktree 側の設定が「追加」になって効かないので、その場合は開始を断る。
- 元のチェックアウトやほかの Worktree で変わるのは `extensions.worktreeConfig=true` の 1 行だけで、push はこれまでどおりできる（`tests/test_gitops.py` で確かめている）。
- 毎サイクル、次を確かめる。
  - Worktree のブランチが研究ブランチのままか
  - 研究ブランチが開始時のコミットから続いているか
  - 研究のコミットが `main` / `origin/main` に入っていないか
  - push の制限が外れていないか
- 読み取りの git は `--no-optional-locks` で動かし、`status` が並行するコミットを邪魔しないようにしている。`index.lock` で失敗したら少し待ってやり直す。

## 8. 二重起動の防止とプロセス

- セッションごとに `flock` を取る。プロセスが落ちればロックは OS が外すので、古いロックが残らない。
- **macOS ではループを launchd のジョブとして起動する**（`launcher = "auto"`、既定）。ResearchBot から起動したループが、Bot の最後の返答の約 30 分後に記録を残さず止まったことがある。
  Orca から起動したプロセスは Orca のプロセスのまとまり（coalition）に入り、新しいセッション（setsid）にしても抜けられないので、Orca が Bot のチャットを片付けるときに一緒に止められたと考えている。
  launchd のジョブは launchd（PID 1）の子として動くので、起動した側の片付けに巻き込まれない。
  - ジョブは `gui/<uid>` のドメインに、ラベル `com.research-automation.<名前>` で置く。plist は `~/.research-automation/sessions/<名前>/launchd.plist`。`KeepAlive` は付けない（落ちても自動では起動し直さず、再開は利用者が resume で決める）。
  - 環境変数は、PATH、HOME、LANG、`RESEARCH_AUTOMATION_*` などだけを渡す（Orca の端末やチャットに結びついた変数は渡さない）。
  - start / resume はロックを取って準備をした後、ロックを外してジョブを起動し、ジョブのループがロックを取ったことを 30 秒まで待って確かめる。
  - `status` は、ループが落ちていたら `launchctl print` の最後の終了コードと終了のシグナルを「落ちたときの記録（launchd）」として出す。ジョブは finalize と次の start / resume のときに外す。
  - launchd を使えないとき（`launcher = "auto"` で起動に失敗したとき、macOS 以外）は、これまでどおり子プロセスで起動する（`launcher = "process"`）。子プロセスにはロックの記述子を渡す。
- ループは `caffeinate -ims -w <pid>` を自分用に張る（Start / Resume ごと）。SIGTERM と Ctrl-C ではログを残して Stop と同じに止まり、SIGHUP では止まらない。想定外の落ち方に備えて `faulthandler` を有効にしている（出力は `controller.log`）。
- Controller が落ちた後の Resume では、実行中だったタスクの状態を確かめる。
  - 終わっていれば（成功でも失敗でも）、Worker の報告を取り込んでサイクルとして記録し（`recovered: true`）、続きから始める。
  - まだ動いていれば（人の操作待ち、利用上限で待っている場合も）、新しいループがそのタスクを引き継いで待ち、終わったらサイクルとして記録する（`adopted: true`）。Manager のターンだったときは、結果を捨てて次のサイクルの Manager からやり直す。
  - 状態を確かめられなければ `stop_unconfirmed` にして再開を断る。

## 9. テスト

`python3 -m unittest discover -s tests -v`

| ファイル | 内容 |
|---|---|
| `test_units.py` | Manager の返答の解釈、指示の雛形、経過のまとめ、状態の保存、ロック、設定。.env の読み込み、設定の `${NAME}`、.env で変える指示の文面 |
| `test_gitops.py` | push の制限が研究用の Worktree にだけ効くこと、既存の Worktree に影響しないこと、安全確認、大きなファイル。指定したファイルだけのコミット、HEAD への復元、前の版の記録の移動 |
| `test_scenarios.py` | Mock で CLI とバックグラウンドのループを通しで動かす: 正常停止、Worker の実行中の停止、停止を確認できない場合と finalize、異常停止、ブランチの切り替えと main へのマージの検出、push の失敗、二重起動、Controller が落ちた後の再開（タスクの引き継ぎ、finalize の後の再開）、ブランチだけからの再開、人の操作待ち、上限時間、大きなファイル、キリのいいところで止める Stop（`--after-task`、`--summary`、予約からすぐの Stop への切り替え） |
| `test_orca_adapter.py` | 偽の orca コマンドで、指示・完了検知・返答・停止・人の操作待ち・エラー、Orca 経由の通しのセッション。利用上限: Orca の自動の続き、research-auto からの続きの指示、待ち時間の上限、上限で待っている間の Stop、落ちた後の引き継ぎと取り込み。Claude の Manager の利用上限: 自動の続き、ターンを終えずに待つ場合、戻る時刻が分からない場合 |
| `test_codex_log.py` | Codex の記録から、利用上限で止まったか、戻る時刻、続きで終わったか、実行中かを読む |
| `test_scenarios.py`（StatusFileTest） | 研究ごとの状況のファイル: Manager の更新が別のコミットになり、次の Manager の指示に入る。Worker が書き換えた状況と確定版（パターンに当たるほかの研究の CONCLUSIONS.md を含む）は元に戻る。確定の外で作られたこの研究の確定版は消える。確定版の一覧（パスと日付だけ）。Manager がほかに変えたファイルの記録。前の版の設定の切り替え。前の版の記録の移動。マージ済みの名前の start を断る |
| `test_scenarios.py`（ConcludeTest） | 確定: 研究中の予約（サイクルの後に確定して続ける。コミットは 2 つのファイルだけ。次の Manager が必ず読む）、stop --conclude（確定してから止める、その後の resume）、止まっているセッションの確定のジョブ（止まったまま、途中の表示と断り）、確定版を書かなかったときの失敗の記録、断る場合（落ちている、停止を確認できていない、予約がある）とすぐに止める Stop での取り消し。status と digest の表示 |
| `test_scenarios.py`（DigestTest） | digest: 前回の報告の後の分だけを出す、`--peek` と `--check`、前回報告したサイクルへの評価、注意は 1 回だけ |
| `test_claude_log.py` | Claude Code の記録から、利用上限で止まったか、戻る時刻（秒とミリ秒、不明）、続きで戻ったか、ほかの API エラーを読む |
| `test_launchd.py` | plist に渡す環境変数と設定。`RA_TEST_LAUNCHD=1` のときは実際に launchd のジョブで起動し、親が PID 1 であること、強制終了の記録、resume、stop を確かめる |

## 10. 利用者ごとの値（.env）

研究対象のリポジトリ、モデル、パス、指示の一部の文面など、利用者ごとに違う値は `.env` に書き、公開しません（雛形は [.env.example](../.env.example)）。

- research-auto は起動するたびに `.env` を読み、`os.environ` に入れる（すでにある環境変数を優先）。launchd で起動したループも自分で読むので、plist には値を渡さない。
- 探す順は、環境変数 `RESEARCH_AUTOMATION_ENV_FILE` で指定したファイル、このリポジトリの `.env`、`~/.research-automation/.env`。最初に見つかった 1 つだけを読む。
- 使う場所:
  - 設定ファイルの文字列の `${NAME}`（`config.py`）。どこにもない変数はエラーにする。
  - 設定の既定値（`worktree_root` の既定は `RA_WORKTREE_ROOT`）。
  - 指示の雛形の文面（`prompts.py` の `ENV_TEXTS`）。`RA_SUMMARY_READERS`、`RA_WORKER_DATA_NOTE`。
  - 準備のコマンド（環境変数としてそのまま渡る）。
  - ResearchBot の指示と権限の雛形（[bots/research-bot/render.py](../bots/research-bot/render.py)）。
- テストは `RESEARCH_AUTOMATION_ENV_FILE` を空にして、利用者の `.env` を読まない。
