# 耕地转移核算台账

按乡镇、图幅上传两期已对齐的地类方格 CSV，按统一的代码对照计算各地类之间的
转移面积与缺测面积。Flask + SQLite，Docker Compose 一键启动。

## 快速开始

```sh
docker compose up --build
# 打开 http://localhost:8000/
```

容器首次启动时把 `samples/` 中的样例灌入 `/data/ledger.sqlite3`（卷内持久化），
之后不会重复覆盖。样例的可操作步骤见 `samples/README.txt`，其中也有一键脚本
`scripts/sample_walkthrough.sh`。

不用 Docker 时：

```sh
pip install -r requirements.txt
python -m app.cli seed --db /tmp/ledger.sqlite3 --samples samples
LEDGER_DB=/tmp/ledger.sqlite3 python -m app.main
```

## 数据模型

* `sheets`：每个（乡镇，图幅名）一条，记录行/列/格数、两期留空格数与校验和。
* `summary_pairs`：图幅内每个「A 期原始代码 × B 期原始代码」的格数。
  换图时只重算本图幅的这一张汇总，原图不入库。
* `sheet_cells`：入库时留档的逐格两期原始代码（`NULL` 为留空）；
  `sheet_codes`：该图幅每期所有非空代码的索引（含对期留空的格）。
  二者与 `summary_pairs` 同事务写入，供核对旧图与删对照使用。
* `mapping`：期别（A/B）+ 原始代码 → 统一地类。
* `meta.state_version`：每次成功提交 +1，查数响应的 `X-State-Version` 即快照版本。

查询时把 `summary_pairs` 与两张 `mapping` 连接并按统一地类分组，得到
「A 期地类 → B 期地类」的转移格数与面积（每格 100 m²）。任一期留空的格
不进入转移矩阵，另按缺测面积统计（A 留空、B 留空、两期皆空及任一期留空的
去重口径）。

## 变更语义

* **单张换图**只解析并替换该图幅的汇总行；同乡镇其他图幅、其他乡镇的数据
  不作任何改动。改对照只更新 `mapping`，不读原图。
* **同一期用码**：换图与核对旧图都按该图幅两期**全部非空代码**核验对照，
  包括某一期有代码、对期留空的格（这些格不进入汇总，但仍是本图幅的用码）。
* **删对照只查库**：已入库图幅仍在用的代码（按 `sheet_codes` 与
  `summary_pairs` 判定）不可删；任一条不可删即整批退回，并列出乡镇和图幅。
  升级前入库的旧图幅在对应期未核对前，删该期对照同样整批退回并列出待核对
  的乡镇和图幅。
* **核对旧图**：重传该图幅入库时的两期原件（须与校验和逐字节一致），
  核验全部用码都有同一期对照后记入核对留档；核对不改汇总与缺测数字，
  失败不生效。旧库升级后查询照常，核对通过即补上逐格留档。
* **核验基准**：换图与改对照都用 `BEGIN IMMEDIATE` 串行提交。校验（两期尺寸、
  代码是否都有生效对照）以拿到写锁那一刻的已提交状态为准，整批生效或整批回退。
  被退回时 HTTP 409，页面回到台账并提示原因，原有数据与查询不受影响。
* **一致读取**：查数走单条 SQLite 读事务（WAL 快照），且内置数据库触发器保证
  任何已提交的汇总代码都有生效对照，所以一次响应不会混入两次提交的数据。

## 自测

```sh
python -m pytest tests -q                     # 22 项，含旧库升级与核对
python scripts/race_check.py --base-url http://localhost:8000 --rounds 30
```

`race_check.py` 对运行中的服务并发发起多轮「换图 / 改对照（有效、无效）」写入，
同时多个线程持续查数，校验：每个响应内部格数闭合、版本头一致、无 5xx、
被退回的写不生效、最终状态可查。
