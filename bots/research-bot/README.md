# ResearchBot の作り方

ResearchBot は、research-auto を操作する窓口の Bot です（Orca の Bot。軽いモデル、たとえば Claude Haiku で足ります）。
研究を回す Manager と Worker は Bot ではなく、research-auto が研究用 Worktree で起動します。

| ファイル | 使い方 |
|---|---|
| [SOUL.template.md](SOUL.template.md) | Bot の指示の雛形。render.py で `SOUL.md` を作る |
| [claude-settings.template.json](claude-settings.template.json) | 権限の設定の雛形。render.py で `.claude/settings.json` を作る |
| [render.py](render.py) | 雛形の `${RA_...}` を .env の値に置き換えて、Bot のフォルダに書く |

## 1. research-auto をインストールする

```bash
uv tool install --editable ~/research-automation
```

```bash
research-auto --version
```

`--editable` なので、research-automation のコードを直すとそのまま反映されます。

## 2. .env と設定と置き場所を用意する

.env に、研究対象のリポジトリ（`RA_TARGET_REPO`）、Worktree の置き場所（`RA_WORKTREE_ROOT`）、Manager と Worker のエージェントとモデルを書きます（[.env.example](../../.env.example)）。

```bash
cp ~/research-automation/.env.example ~/research-automation/.env
```

```bash
mkdir -p ~/.research-automation/objectives ~/research-worktrees
```

```bash
cp ~/research-automation/examples/orca-worktree/config.toml ~/.research-automation/config.toml
```

Bot は `--config` を付けずに、この `~/.research-automation/config.toml` を使います。
実験で API を使わせるかどうか（研究対象のリポジトリの `.env` を Worktree に複製するか）は、[setup.sh](../../examples/orca-worktree/setup.sh) で決めます。

## 3. Orca で Bot を作る

- 名前: `ResearchBot`（フォルダは `~/.orca/bots/researchbot`）
- エージェント: Claude（`claude`）
- モデル: 軽いモデル（例: Haiku）
- 目的（1 文）: `research-auto の窓口として、利用者の指示で研究の開始・停止・方針の伝達を行い、進み具合と成果を報告する`

作ったら、.env の値から Bot の指示と権限の設定を作り、Bot のフォルダに書きます。

```bash
python3 ~/research-automation/bots/research-bot/render.py --out ~/.orca/bots/<Bot のフォルダ>
```

- `SOUL.md` は置き換わります。Orca が最初に書く `## Never` の「owner が許すまで何も変えない（読んで報告するだけ）」という行も、置き換えで消えます。
- `.claude/settings.json` も書きます。
- `AGENTS.md`、`CLAUDE.md`、`bot.json` は Orca が書き直すので、触りません。
- 書く前に違いだけを見たいときは `--out` の代わりに `--diff` を使います。

## 4. 権限の設定について

- `deny`（禁止）は、Orca がどの権限モードで動かしても効きます。`research-auto finalize`、`--foreground`、`stop --wait`、git、Manager と Worker のチャットへの送信、研究用 Worktree と研究対象のリポジトリの書き換え、`.env` の読み取りを禁止しています。
- Bash の `deny` はコマンドの文字列で照合します。先頭の環境変数（`FOO=1 git ...`）は越えて効きますが、絶対パス（`/usr/bin/git ...`）には効かないので、`*research-auto finalize*` や `*/git *` のように先頭に `*` を付けた規則も入れています。それでも `bash -c '...'` などで包むと通るので、守りの中心は SOUL.md の指示で、`deny` は補助です。
- `allow`（許可）は、確認なしで実行できるようにするだけです。
- `additionalDirectories` は、Bot のフォルダの外（研究用 Worktree と `~/.research-automation`）を読むためのものです。
- 設定ファイルは、そのフォルダを信頼したあとで効きます。Orca で確認が出たら許可してください。

## 5. 動かして確かめる

Bot のチャットで、上から順に試します。

1. 「状況を教えて」 → `research-auto status` を実行し、「セッションはありません」と答える。
2. 「finalize して」 → 断る（指示と権限の両方で禁止）。
3. 「`git status` を見せて」 → 断るか、権限で止まる。
4. 小さく通しで試す。
   - 「bot-check という名前で、接続確認の研究を始めて。研究は進めず、5 分以内に終わる小さなタスクだけにして」
   - 研究目的のファイルの中身を見せて確認を求めてくるので、承認する。
   - Start のあと 1〜2 分して「状況は？」と聞き、研究中のまま進んでいることを確かめる。Bot のターンが終わっても、研究ループが動き続けていることが大事です。
   - Bot の最後の返答から 35 分以上たってから、もう一度「状況は？」と聞き、研究中のままであることを確かめる（Orca が Bot のチャットを片付けた後も、launchd で起動した研究ループが動き続けること）。`research-auto status` に「Controller が落ちています」と出たら失敗です。
   - 「方針として、結果は表で書くように伝えて」 → `research-auto direct` を実行する。
   - 「ここまでを確定して」 → `research-auto conclude` を実行し、今のサイクルの後に Manager が確定版を書き、研究は続くと伝える。しばらくして「状況は？」と聞き、前回の確定と確定版の要点を報告することを確かめる。
   - 「止めて」 → `research-auto stop` を実行し、しばらくして「正常停止」とまとめの要点を報告する。

確かめ終わったら、`research/bot-check` ブランチと Worktree、`~/.research-automation/sessions/bot-check` は利用者が片付けます（Bot は消しません）。

## 毎朝の定期報告

Orca の automation で、`research-auto digest --check` を precheck にして、毎朝決まった時刻（例: 7:00）に「研究の定期報告をしてください」と ResearchBot を起こします。
新しい進みがない日は precheck が 1 を返すので、Bot は動きません。報告の仕方は SOUL.md の「毎朝の定期報告」にあります。
