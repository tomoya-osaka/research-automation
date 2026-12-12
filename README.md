# research-automation

Manager と Worker の AI エージェントに研究を回させる制御プログラムです。

- **Controller**（このプログラム）: 研究ループ、開始・停止、Git、状態の管理
- **Research Manager**（AI）: 研究方針の決定、結果の評価、次のタスクの指示
- **Research Worker**（AI）: 論文調査、仮説検証、実装、実験

AI との接続部分は分けてあり、今は Orca のチャットと、テスト用の Mock に対応しています。
Orca では、Bot のチャットに送るほか、研究用 Worktree でエージェントを起動して Worker にできます（`launch`）。
研究対象のリポジトリには依存しないので、別の研究にも使えます。

設計の詳細と、Orca CLI を調べた結果は [docs/design.md](docs/design.md) にあります。

## 約束していること

- 研究は、利用者が Stop するまで続けます。Manager が「目的を達成した」と言っても止めません。止まるのは Stop と異常のときだけです。
- `main` へのマージも、リモートへの push もしません。研究用の Worktree では push 自体が失敗するように設定します（ほかの Worktree には影響しません）。成果を採用するかどうかは利用者が決めます。
- タスクが止まったことを確認できないときは、成果を確定せず（コミットもまとめも作らず）、再開もしません。
- AI の利用上限でタスクが止まったときは、失敗にせず、上限が戻るまで待って続けさせます（待つ時間はタスクの上限時間に数えません）。Worker の Codex にも Manager の Claude にも対応しています。
- macOS では研究ループを launchd のジョブとして起動するので、Start / Resume を実行したプロセス（Orca の Bot など）が終わっても研究は止まりません。

## 必要なもの

- Python 3.11 以上（標準ライブラリだけで動きます）
- git
- Orca 1.4.290 以上（Orca の Bot を使う場合）

## インストール

```bash
git clone https://github.com/tomoya-osaka/research-automation.git ~/research-automation
```

```bash
uv tool install --editable ~/research-automation
```

インストールせずに使う場合は `PYTHONPATH=~/research-automation/src python3 -m research_automation ...` で動きます。

## 利用者ごとの値（.env）

研究対象のリポジトリ、モデル、パスなど、利用者ごとに違う値は、リポジトリの一番上の `.env` に書きます。
`.env` は .gitignore に入っているので、コミットされません。雛形の [.env.example](.env.example) をコピーして書き換えます。

```bash
cp ~/research-automation/.env.example ~/research-automation/.env
```

| 変数 | 意味 |
|---|---|
| `RA_TARGET_REPO` | 研究の対象のリポジトリ（ResearchBot の指示と権限に入る） |
| `RA_WORKTREE_ROOT` | 研究用 Worktree を作る場所（設定の `worktree_root` の既定値） |
| `RA_MANAGER_LAUNCH` / `_MODEL` / `_EFFORT` / `_LABEL` | Manager に使うエージェント、モデル、effort、利用者への説明での呼び名 |
| `RA_WORKER_LAUNCH` / `_MODEL` / `_EFFORT` / `_LABEL` | Worker の同じもの |
| `RA_SUMMARY_READERS` | 成果のまとめを読む人（まとめを書かせる指示に入る） |
| `RA_WORKER_DATA_NOTE` | Worker への指示の「空き容量」に足す 1 項目（空なら足さない） |
| `RA_SETUP_COMMAND` | Worktree を作った直後に実行するコマンド（`examples/orca-worktree` の設定で使う） |
| `RA_SETUP_UV_PROJECTS` / `RA_SETUP_EXCLUDE` | 準備のスクリプト（`examples/orca-worktree/setup.sh`）で、uv で仮想環境を作り直すフォルダと、複製しないフォルダ |

- research-auto は起動したときに `.env` を読みます（launchd で動く研究ループも同じ）。すでに環境変数にある値は上書きしません。
- 探す順は、環境変数 `RESEARCH_AUTOMATION_ENV_FILE` で指定したファイル、このリポジトリの `.env`、`~/.research-automation/.env` です。
- 設定ファイル（TOML）の文字列には `${RA_MANAGER_MODEL}` のように書けます。どこにもない変数を書くとエラーになります。

## 使い方

```bash
# 研究を始める（origin/main の最新から research/<名前> ブランチと Worktree を作り、バックグラウンドで回す）
research-auto start --repo ~/research/my-project --name topic-v1 --objective objective.md

# 状況を見る（名前を省くと全セッション）
research-auto status topic-v1

# 止める（新しいタスクを止め、実行中のタスクに停止を指示し、止まったことを確かめてから成果をまとめる）
research-auto stop topic-v1 --wait
research-auto stop topic-v1 --after-task   # キリのいいところで止める（実行中のタスクに割り込まず、今のサイクルが終わってから）
research-auto stop topic-v1 --summary      # 今のサイクルの後、Worker に成果のまとめを書かせてから止める
research-auto stop topic-v1 --conclude     # 今のサイクルの後、Manager に確定版を書かせてコミットしてから止める

# ここまでを確定する（Manager にこの研究の確定版を書かせ、研究ブランチにコミットする）
research-auto conclude topic-v1   # 研究中なら今のサイクルの後に書かせて研究を続け、止まっていれば止めたまま書かせる

# 再開する
research-auto resume topic-v1
research-auto resume --repo ~/research/my-project --branch research/topic-v1   # 手元に記録がないとき

# 研究の途中で方針を伝える（次に Manager がタスクを決めるときに渡す。止まっている間なら再開したときに渡す）
research-auto direct topic-v1 "評価には再現率も使い、小さいデータセットの結果を優先して見てください"
research-auto direct topic-v1 --file direction.md

# 前回の報告の後に増えた進み（終わったサイクル、分かったこと、停止など）。毎朝の定期報告に使う
research-auto digest              # すべての研究。どこまで報告したかを覚える
research-auto digest --check      # 新しい進みがあれば 0、なければ 1（automation の precheck 用）
research-auto digest topic-v1 --peek   # 見るだけ（覚えない）

# 停止を確認できなかったセッションの後処理（止まったことを確かめ直してから成果を確定する）
research-auto finalize topic-v1
research-auto finalize topic-v1 --confirmed   # 自分で止まったことを確かめた場合
```

`--foreground` を付けると前面で動きます（Ctrl-C で Stop と同じように止まります）。

AI を使わずに動きだけを確かめるには、Mock の設定を使います。

```bash
research-auto start --repo <リポジトリ> --name demo --objective examples/objective.md --config examples/config.mock.toml
```

## 状態

| 状態 | 意味 | 成果の確定 | Resume |
|---|---|---|---|
| 研究中 `running` | ループが回っている | サイクルごとにコミット | — |
| 正常停止 `stopped` | Stop の指示で止まった。タスクの停止を確認済み | した | できる |
| 異常停止 `failed` | 異常で止まった。タスクの停止を確認済み | した（まとめに理由） | できる |
| 停止を確認できていない `stop_unconfirmed` | タスクが止まったことを確認できない | **していない** | **できない**（先に finalize） |
| Controller が落ちています | 状態は研究中だがプロセスがない | — | できる。終わっていたタスクはサイクルとして取り込み、まだ動いているタスクは引き継いで待つ |

異常停止になるのは次のときです。

- Manager か Worker が続けて 3 回失敗した（上限時間の超過、2 回続けて読めない JSON を含む）
- AI の状態を、再試行しても取得できない
- Git の安全確認に引っかかった（ブランチの切り替え、研究のコミットが main に入った、push の制限が外れた）
- コミットに失敗した、想定外の例外が起きた

人の操作待ち（権限の確認など）では止めず、`status` に表示して待ち続けます。
AI の利用上限で止まったときも止めず、`status` に「利用上限: 戻る見込み …」と出して待ちます。
上限が戻ってから 15 分たっても Orca が自動で続けなければ、research-auto が続きを指示します。戻る時刻が分からないときは 1 時間ごとに続きを指示します。
12 時間待っても再開しなければ異常停止します（`usage_limit_grace_s`、`usage_limit_retry_s`、`usage_limit_max_wait_s`）。

## ファイルの置き場所

| 何を | どこに |
|---|---|
| 研究ブランチ | `research/<名前>`（追従先なし） |
| Worktree | `<worktree_root>/<リポジトリ名>/<名前>`（既定は .env の `RA_WORKTREE_ROOT`、なければ `~/research-worktrees/`） |
| 研究の記録（コミットする） | Worktree の `research-log/<名前>/`: `objective.md`、`session.json`、`journal.jsonl`、`reports/*.md` |
| 研究の状況（コミットする） | Worktree の `research-log/<名前>/STATUS.md`（`status_file`）。研究ごとに 1 つ。Manager が毎サイクル書き換える |
| この研究の確定版（コミットする） | Worktree の `research-log/<名前>/CONCLUSIONS.md`（`conclusions_file`）。利用者が確定を頼んだときに Manager が書く |
| 確定版（書き換えない） | Worktree の `RESEARCH_SUMMARY.md` と `research-log/*/CONCLUSIONS.md`（`frozen_files`）。誰かが書き換えたら、コミットの前に元に戻す |
| 実行時の状態（コミットしない） | `~/.research-automation/sessions/<名前>/`: `state.json`、`lock`、`stop.request`、`conclude.request`（確定の予約）、`controller.log`、`launchd.plist`、`digest.json`（どこまで報告したか） |

`research-log/<名前>/` は Resume に必要なのでブランチにコミットします。研究ごとにフォルダを分けているので、研究ブランチを main にマージした後に別の研究を始めても、記録は混ざりません。
前の版（`research-log/` の直下に記録を置いていた版）で始めた研究は、resume のときに `research-log/<名前>/` へ移してコミットします。

### 研究の状況のファイルと確定版

研究の引き継ぎの中心は、研究ごとの `research-log/<名前>/STATUS.md` です（設定 `status_file`、既定 `research-log/{name}/STATUS.md`。`{name}` はセッション名に置き換えます。空にすると使いません）。

- Manager は毎サイクル、直前の Worker の作業を評価するときに、このファイルを直接書き換えて今の状況に合わせます。Manager が書き換えてよいのはこのファイルだけです。
- research-auto は、Manager のターンの後にこのファイルだけをコミットします（「サイクル N: 研究の状況を更新」）。次のサイクルの Manager には、このファイルの中身を渡します（`status_max_chars`、既定 15,000 字まで。超えた分は Manager がファイルを読みます）。
- 中身は毎サイクル Manager への指示に入るので、Manager にはその 3 分の 2（既定 1 万字）を長さの目安として伝えます。照合の細部や事前登録の一覧、ファイルの一覧は書かずに、実験の README や journal のパスにさせます。
- Worker はこのファイルを書き換えません。書き換えていたら、サイクルのコミットの前に Manager の版に戻します。
- 研究ごとにファイルが違うので、2 つの研究を並べて回しても、順に main にマージしても、ぶつかりません。

確定版は、確定した研究のまとめです（設定 `frozen_files`、既定 `["RESEARCH_SUMMARY.md", "research-log/*/CONCLUSIONS.md"]`。パターンを使えます）。
Manager も Worker も書き換えず、書き換えられていたら research-auto がコミットの前に元に戻し、journal と `digest` に「元に戻しました」と残します。
Manager への指示には「確定版の一覧」として、確定版のパスと最後のコミットの日付だけを載せます（中身は長いので載せず、Manager が必要に応じて読みます）。
新しい結果が確定版と食い違ったら、Manager は研究の状況のファイルの「否定されたこと、条件つきになったこと」に、どの確定版のどの節と食い違うかを書きます。

### ここまでを確定する（conclude）

`research-auto conclude <名前>` で、Manager にこの研究の確定版 `research-log/<名前>/CONCLUSIONS.md`（設定 `conclusions_file`）を書かせます。

- 確定版の節は、1 研究目的（要約）、2 結論、3 主張と根拠、4 確かめられたこと、5 否定されたこと・条件つきになったこと、6 決めたこと、7 残った問い、8 成果物の場所、9 確定の記録 です。1〜7 節の番号は、研究の状況のファイルと同じです。
- Manager は、記録で確かめられたことだけを確定版に移し、研究の状況のファイルには 1 行とパス（「確定版の 3 節を参照」）と、まだ確定していないことと次の計画だけを残します。
- research-auto は、確定版と研究の状況のファイルの 2 つだけを研究ブランチにコミットします（「<名前>: 確定（サイクル N まで）」）。main には入れません。確定版が書き換えられなかったときは、失敗として journal に残し、コミットしません。
- 研究中なら、実行中のタスクには割り込まず、今のサイクルが終わってコミットした後に書かせて、研究を続けます。止まっていれば、確定だけをバックグラウンドで行い、止めたままにします。
- `stop <名前> --conclude` は、今のサイクルの後に確定してから止めます。予約の後に `stop <名前>` を実行すると、すぐに止め、確定の予約は取り消します。
- Controller が落ちているとき（先に resume）、停止を確認できていないとき（先に finalize）、確定の予約や確定の途中のときは断ります。
- 確定の後も resume できます。次の Manager は、この研究の確定版を必ず読んでから次のタスクを決めます。確定版は、普段のサイクルでは誰も書き換えられません（書き換えたり作ったりすると元に戻します）。
- `status`、`digest`、停止時のまとめに、確定の予約、確定の途中、前回の確定（日時、サイクル、場所）が出ます。
- `stop --summary` とは別のものです。`--summary` は Worker がここまでの経過を読み物としてまとめ、`conclude` は Manager が研究の状況から確定したことを確定版に移します。研究ブランチを main にマージする前に、conclude しておくと、次の研究がこの研究の結論を確定版として読めます。

前の版（研究の状況のファイルが一番上の `RESEARCH_STATUS.md` だった版）で始めた研究を resume すると、研究ごとの `research-log/<名前>/STATUS.md` に切り替えます（設定で `status_file` を変えていたときは、そのまま使います）。
新しいファイルはまだないので、最初のサイクルで Manager が研究目的、これまでの経過、journal、成果物から作り直します。一番上の `RESEARCH_STATUS.md` は消さずに残し、Manager には材料として読んでよいと伝えます。
前の版で起動して今も動いているループには、確定を予約できません。一度止めて resume してから使ってください。

## 設定

[examples/config.toml](examples/config.toml) を `~/.research-automation/config.toml` に置くか、`--config` で指定します。
設定は Start のときにセッションに保存され、Resume では `--config` を付けない限り同じ設定を使います。

### Worker を研究用 Worktree で起動する

`[worker]` に `bot` の代わりに `launch = "codex"`（`orca agent installed` の id）を書くと、
Start のときに研究用 Worktree でそのエージェントをチャットとして起動し、Worker にします（`model`、`effort` も指定できます）。
Resume では、前のチャットが残っていれば使い続けます。チャットの ID は `status` に出ます。
研究対象のリポジトリは Orca に登録しておいてください。

### 研究ループの起動方法（launcher）

既定の `launcher = "auto"` では、macOS なら研究ループを launchd のジョブ（`com.research-automation.<名前>`）として起動し、それ以外では子プロセスとして起動します。
Orca の Bot から起動したプロセスは、Bot のチャットが片付けられると一緒に止められるためです。
ループが落ちたときは、`status` に launchd の記録（最後の終了コードと終了のシグナル）が出ます。子プロセスで起動したいときは `launcher = "process"` にします。

### Worktree の準備（setup_command）

新しい Worktree には、git に入っていないデータや仮想環境がありません。`setup_command` に書いたコマンドを、
Worktree を作った直後にその中で実行します（環境変数 `RA_SOURCE_REPO`、`RA_WORKTREE`、`RA_SESSION`）。
失敗したり、git で管理するファイルを変えたりしたら、Start を失敗にして Worktree とブランチを消します。

### Manager と Worker を研究用 Worktree で起動する設定

[examples/orca-worktree/](examples/orca-worktree/) にあります。

- Manager も Worker も Bot にせず、研究用 Worktree で起動する（どのエージェントとモデルを使うかは .env の `RA_MANAGER_*`、`RA_WORKER_*`）。
- `setup.sh` は、git に入っていないデータを APFS のクローンで複製し（数十 GB でも 1 分ほど、容量はほとんど使わない）、
  複製した仮想環境の中のパスを Worktree に書き換え、.env の `RA_SETUP_UV_PROJECTS` に書いたフォルダの仮想環境を `uv sync` で作ります。
  研究対象のリポジトリの `.env`（API キー）は複製しません。
- 空き容量が 40GB を下回ると、Manager と Worker に片付けを優先させます。20GB を下回ると、実行中のタスクを止めて研究を止めます（`min_free_gb`、`warn_free_gb`）。
  Worker には、使い終わったダウンロードや生成物を消しながら作業するよう指示しています（研究を始める前からあるものは消さない）。
- 外部の API（OpenAI などの LLM の API、ほかのマシンの推論サーバーなど）は、利用者の許可がなければ使わないよう、Manager と Worker の雛形に書いてあります。
  許可は `research-auto direct` で、どの API を何のためにどこまで使ってよいかを伝えます（API キーの扱い、たとえば元のチェックアウトの `.env` をコピーしてよいかも書く）。
  Manager が API を使いたいときは、研究を続けたまま「利用者への相談」として `status` と停止時のまとめに出します。
- `connection_check.toml` は接続確認用です（Manager を Mock にして、Worker に短いタスクと長いコマンドをさせ、途中で Stop する）。

## テスト

```bash
python3 -m unittest discover -s tests -v
RA_TEST_LAUNCHD=1 python3 -m unittest discover -s tests -p test_launchd.py -v   # 実際に launchd のジョブを作って確かめる（macOS）
```

一時ディレクトリに origin の代わりの bare リポジトリを作って試します。利用者の git の設定やリポジトリには触れません。
Orca との接続は、偽の `orca` コマンド（`tests/fake_orca.py`）で確かめます。

## 次の段階

- Manager を Bot にする場合は、専用の Bot にしてください（ほかの用途のメッセージが混ざると、返答の取り出しを誤ることがあります）。
  Bot は `~/.orca/bots/<名前>` で動くので、研究用 Worktree（.env の `RA_WORKTREE_ROOT`）を読む許可も先に与えてください。
  `examples/orca-worktree` の設定では Bot にせず、Worktree で起動します。
- Worktree で起動するエージェントが権限の確認で止まらないよう、Orca 側の設定を確かめてください。許可の確認で止まると、Controller は人の操作待ちとして待ち続けます。
- Manager の返答は、最後に ```json のコードブロックで `next_task`（と任意の `request_to_user`）を返す形にしてあります（[prompts/manager.md](src/research_automation/prompts/manager.md)）。
- 窓口の Bot（Research Bot）の指示、権限の設定、作り方は [bots/research-bot/](bots/research-bot/) にあります。
- 窓口の Bot（Research Bot）から操作するときは、`research-auto` のコマンドだけを使わせ、`finalize --confirmed` は打たせないでください（止まったことを人が確かめるためのものです）。`stop --wait` は数分かかることがあるので、`stop` の後に `status` で確かめる使い方にしてください。

## ライセンス

MIT（[LICENSE](LICENSE)）
