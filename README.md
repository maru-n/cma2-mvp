# CMA 2.0 MVP

CMA（Concurrent Modular Agent）2.0 の計算モデルを確かめるための最小の Runtime である。Module は自分の Behavior と State を持つ個体で、非同期に活動しながら、自分自身を複製し、書き換え、終了できる。変化した System 全体を一つの Image に保存し、別のプロセスで再開したり、独立した System に分岐したりできる。

既存の CMA のコード、MQTT、ChromaDB には依存しない。標準ライブラリだけで動く。

## 動かす

[uv](https://docs.astral.sh/uv/) で環境を管理する。Python は 3.12 以上を使う。

```bash
git clone https://github.com/maru-n/cma2-mvp.git
cd cma2-mvp
uv sync

uv run pytest                                 # ネットワークも API key も不要
uv run python examples/demo.py                # 変化、保存、復元、fork を通しで実演する
uv run cma2 gui --seed examples/seed.json     # ブラウザの GUI
uv run cma2 shell --seed examples/seed.json   # 対話 Shell
```

macOS で「デスクトップ」や「書類」を iCloud Drive と同期している場合、その下に clone したときは、`uv` を使う前に端末ごとに次を実行する。

```bash
export UV_PROJECT_ENVIRONMENT=venv.nosync
```

これをしないと、しばらくして `ModuleNotFoundError: No module named 'cma2'` になる。`.venv` の中のファイルに hidden フラグが付き、Python が editable install の `.pth` を読み飛ばすためである。名前が `.nosync` で終わるディレクトリでは、この問題は起きない。

Shell は常に paused で始まる。次の順に打つと、`examples/demo.py` の前半を手で追える。

```text
modules
resume
wait
pause
modules
history
send m-001 {"text": "for later"}
snapshot evolved.cmaimage.json
quit
```

初期の Module は General と Counter の二つである。General は birth で自分を clone し、Worker と Temporary を生む。Worker は Blackboard に書き込み、親に Message を送る。Temporary は書き置きを残して終了する。General は Worker の Message を受け取ると、自分の Behavior を `counter` に置き換える。

保存した Image は seed なしで開ける。

```bash
uv run cma2 shell --image evolved.cmaimage.json          # 同じ System の続き
uv run cma2 shell --image evolved.cmaimage.json --fork   # 新しい System ID を持つ分岐
uv run cma2 shell                                        # 空の System
```

## GUI

```bash
uv run cma2 gui --seed examples/seed.json   # 新しい System
uv run cma2 gui --image evolved.cmaimage.json [--fork]
```

ブラウザで `http://127.0.0.1:8765/` が開く。Shell と同じ Kernel を操作する別の入口で、GUI だけの状態は持たない。起動時の option は Shell と共通で、ほかに `--port` と `--no-browser` がある。

- **Map**：親子関係、実際に観測された Message、Blackboard への書き込みを線で区別する。線は固定の配線ではない。Message の件数は、history に残っている分と Mailbox にある分だけを数える。
- **詳細**：Map で選んだ Module や Blackboard の中身を表示する。Message はいつでも送れる。Clone、Behavior の置き換え、Sleep、Terminate、追記は paused のときだけできる。
- **History**：直近 200 件。行を開くと記録の全体が見える。
- **保存**：相対パスは `cma2 gui` を実行したディレクトリが基準になる。

System は端末のプロセスの中にある。タブを閉じても動き続け、開き直せば続きが見える。終えるには端末で Ctrl-C を押す。未保存の変更があれば止まって待つので、ブラウザで保存するか、もう一度 Ctrl-C で破棄する。

同じマシンからだけ接続でき、ほかの Web サイトからの操作は拒否する。認証はないので、同じマシンのほかのユーザーからは操作できる。

Module の State のうち、次の三つは画面に描かれる。どの Module も使える約束で、Kernel は関知しない。

- `color`：`"#3a7bd5"` の形の色。Map の Module に付く。
- `talk`：人間との会話。`[{"from": 名前, "text": 文章}]` の形で、人間の発言は `from` を `"human"` にする。詳細に会話と入力欄が出て、入力は `{"text": ...}` の Message としてその Module に届く。rule の `human` が使っている。
- `scene`：簡単な絵。`{"size": [幅, 高さ], "items": [...]}` の形で、`items` には `rect`、`circle`、`line` を置く。詳細の上部に出る。

Module が 24 個を超えると、二世代目以降は小さな印になり、Map は系統樹として見える。

## デモ

どれも paused で始まるので、ブラウザで Resume を押す。Message は、Map で Module を選んで「Message を送る」から、実行中にも送れる。

### 自己複製：環境の色に適応する個体群

```bash
uv run cma2 gui --seed examples/evolution_seed.json
```

各個体は自分の色を、遺伝子として Behavior の中に持つ。十分なエネルギーがたまると、少し違う色の自分を clone し、寿命が来ると終了する。環境に近い色の個体ほど早くエネルギーがたまる。個体を選別する Module はない。

- `Climate` に `{"color": "#3a7bd5"}` を送ると、環境が青に変わる。一分ほどで、個体群の色が青に寄っていく。変異は乱数なので、経過は毎回違う。
- `Census` は人口を数える Module で、横軸が時間の図を描く。上の帯が環境の色、下が個体群の色の内訳である。
- 2 分弱で `max_events` に達して止まる。続けるには Policy で上限を上げる。

### LLM：自分でチームを作る agent

```bash
uv run cma2 gui --seed examples/agent_seed.json --scripted-llm examples/agent_script.json   # 無料
uv run --extra openai cma2 gui --seed examples/agent_seed.json --live-llm                    # 費用が発生する
```

Resume を押し、右の会話欄に課題を書いて送る。Resume の前に送ってもよく、そのときは Resume した後に届く。

最初の Module は `Human` と `Agent` の二つである。`Human` は人間との窓口で、書いた文章を `Agent` に渡し、`Agent` の言葉を会話として残す。LLM は使わない。

`Agent` は課題に必要な専門家を考え、その prompt を書いて clone する。専門家は並行に `work` へ提案を書き、`Agent` に報告する。続いて生まれる批評役は、直すべき提案の書き手に直接 Message を送って終了する。最後に `Agent` が結論を `answer` と会話に書く。途中で補足を送ると、結論に反映する。結論の後に次の課題を送ると、新しいチームを作る。

`--scripted-llm` では、モデルを呼ばずに、用意した応答を返す。流れを見るためのもので、何を入力しても同じ例題が動く。

`--live-llm` では役割も内容もモデルが決めるので、途中で止まることもある。長い JSON を正しく書けるモデルが必要で、7B のローカルモデル(Qwen2.5-7B-Instruct、4 bit)では、課題を固定していた前の版が最後まで進まなかった。呼び出しは起動時に 1 回、課題一つにつき 10 回ほどで、`max_llm_calls` の 24 回で止まる。続けるには Policy で上限を上げる。

### ロボット：Perception、Think、Action

```bash
uv run cma2 gui --seed examples/robot_seed.json
```

部屋の中の的を集める、2D のシミュレーションである。`World` が部屋と身体を受け持ち、心の側は三つの Module に分かれている。互いの State は見えず、Message だけでつながる。

| Module | 役割 | 速さ |
|---|---|---|
| `Perception` | 距離センサーの値から、物の位置を割り出す。新しいことだけを `Think` に伝える | 毎回 |
| `Think` | 見つけた的を覚え、次の行き先を決める。理由を `thoughts` に書く。障害物のことは知らない | 1 回に約 1 秒 |
| `Action` | 障害物をよけながら、言われた行き先に向かう。理由は知らない | 毎回 |

`World`、`Perception`、`Think` を選ぶと、実際の部屋、センサーに見えているもの、`Think` が信じていることを、それぞれの絵で比べられる。

- `World` に `{"target": [8.5, 7]}` を送ると、的が増える。`Think` は物音を聞いて、もう一度見て回る。
- `Think` に `{"go": [5, 4.5]}` を送ると、そこへ先に向かう。
- Pause して `Think` を Sleep にすると、ロボットは最後に決めた行き先までは進み、そこで止まる。Wake すると続きを考える。`Perception` を Sleep にすると、その場で止まる。

## Shell

| コマンド | 挙動 | 使える状態 |
|---|---|---|
| `status` | System ID、使用量、予算、未保存の変更 | 常に |
| `modules` / `inspect <id>` | 個体の一覧／一つの個体の全情報 | 常に |
| `boards` / `board <name>` | Blackboard の一覧／内容 | 常に |
| `history [n]` | 最近の n 件（既定 30、0 で全件）。時刻は UTC | 常に |
| `send <id> <json>` | Message を送る | 常に |
| `resume` / `pause` | 実行／協調的な停止 | |
| `wait [秒]` | 処理できる Event がなくなるまで待つ（既定 60 秒） | 常に |
| `append <board> <json>` | Blackboard に追記する | paused |
| `create <file>` / `modify <id> <file>` | spec から個体を作る／Behavior を置き換える | paused |
| `clone <id>` | Behavior を複製し、空の State を持つ個体を作る | paused |
| `sleep` / `wake` / `terminate <id>` | Lifecycle を変える | paused |
| `policy <key> <value>` | 上限を変える | paused |
| `snapshot <path> [--overwrite]` | Image を保存する | paused |
| `quit` | 停止して終わる。未保存の変更があれば、もう一度 `quit` を求める | 常に |

`status`、`wait`、`policy` は仕様の最小セットに足したものである。使い切った予算は Image にも fork にも引き継がれるので、続けて動かすには `policy` で上限を上げる。

## LLM を使う

`--live-llm` を付けたときだけ OpenAI API を呼ぶ。**費用が発生する。**

```bash
export OPENAI_API_KEY=...
export CMA2_MODEL=...        # Chat Completions の JSON mode に対応した model ID
uv run --extra openai cma2 shell --seed examples/llm_seed.json --live-llm
```

- Module が指定できる model は alias の `default` だけで、`CMA2_MODEL` に対応する。
- 一つの Turn につき呼び出しは一回である。SDK の retry も無効にしている。出力は最大 4,096 token に制限する。
- 回数と出力長は制限するが、金額の上限を厳密に保証するものではない。timeout した呼び出しにも課金され得る。
- API key は prompt、history、Image に入らない。API のエラーは種類と HTTP status だけを記録する。
- `--record-llm-raw` を付けると、モデルの生の出力を先頭 8,192 文字まで history に残す。
- `--live-llm` も `--scripted-llm` もなしに `llm` の Module を動かすと、その Event は失敗として消費される。Shell は起動時に警告する。

## 計算モデル

- **Turn**：一つの Module は一度に一つの Event を処理する。handler はコピーを受け取り、`{"state": {...}, "actions": [...]}` を提案する。Kernel がすべてを検証し、全体を反映するか、何も反映しないかのどちらかにする。失敗した Turn も Event を消費し、理由を history に残す。自動では再試行しない。
- **正本**：実行中の System が唯一の正本である。seed は導入時に一度読むだけで、その後は参照しない。
- **clone**：子は新しい ID、空の Mailbox、birth Event を持つ。State は `inherit_state` が true のときだけ、同じ Turn の新しい State を写す。Action は順に適用するので、`self.modify` の後の clone は新しい Behavior を写す。
- **create**：Module が `module.create` で作った個体は、作り手を親として lineage に記録する。人間が作った個体の親は `null` である。
- **権限**：子の権限は親の部分集合に限る。Module は policy を変更できない。
- **宛先**：同じ Turn で生まれた個体には、まだ Message を送れない。子が birth で lineage を見て、親に連絡する。
- **予算**：`max_events` に達すると、すべての dispatch が止まる。`max_llm_calls` に達すると `llm` の Module だけが止まる。待っている Event は Mailbox に残る。
- **Image**：paused のときだけ保存できる。一時ファイルに書き、検証を終えてから一度に公開する。開くときには ID、宛先、lineage、権限、上限などをすべて検証する。

### Rule を足す

`src/cma2/behavior.py` に async 関数を書き、`RULES` に名前を登録する。デモの rule は `rules_evolution.py` と `rules_robot.py` にある。Image には handler の名前と config だけが入る。既存の handler の挙動を変えたら、`model.py` の `RUNTIME_VERSION` も変える。

handler は信頼済みのコードとして扱う。`await` せずに CPU を占有すると、timeout も pause も効かない。

## 上限

`policy` の値は、seed の `policy` か Shell で変えられる。

| policy | 既定値 |
|---|---|
| `max_modules`（alive と sleeping の合計） | 32 |
| `max_active`（同時に動く Turn） | 4 |
| `max_events`（開始した Event の累計） | 200 |
| `max_mailbox`（処理中の Event も数える） | 64 |
| `max_llm_calls`（開始した呼び出しの累計） | 20 |
| `turn_timeout_s` | 60 |

次の上限は固定である。

| 対象 | 値 |
|---|---|
| State、Behavior（prompt を含む）、payload、Blackboard のエントリ | それぞれ 64 KiB |
| Module と Blackboard の合計 | 12 MiB |
| history | 2,000 件かつ 4 MiB。超えると古いものから消える |
| 一つの Turn の Action | 64 個 |
| JSON の深さ | 64 段 |
| LLM の prompt に入れる Blackboard | 新しいものから 64 KiB。省いた件数も渡す |

## 範囲と制約

実装していないもの：分散実行、常駐デーモン、タイマー、pub/sub、Blackboard の購読・検索・更新・動的な生成、外部ツール、コードの生成と実行、クラッシュからの復旧、Replay。

- 保存していない変更は、プロセスが落ちると失われる。
- 同じ Image を `--fork` なしで二つ開くと、同じ System ID の System が二つできる。これは検出しない。
- Image は暗号化も署名もしない。State、Blackboard、Message の内容はそのまま入る。
- history の大きな値は、サイズと SHA-256 だけを残す。history から State を再構成することはできない。

## 構成

```text
src/cma2/
  model.py      Module / Event / System の record と、JSON データの検証
  kernel.py     状態を変更する唯一の場所。transaction、権限、Lifecycle
  runtime.py    asyncio の scheduler、pause / resume、timeout
  behavior.py   信頼済みの rule handler
  rules_evolution.py, rules_robot.py   デモの rule
  llm.py        prompt の構成、FakeProvider、台本の Provider、OpenAI の Adapter
  image.py      seed、snapshot、restore、fork、Image の検証
  cli.py        起動と対話 Shell
  gui.py        ローカルの HTTP server。web/ の画面から Kernel を操作する
examples/       seed と実演スクリプト
tests/          オフラインのテスト
```
