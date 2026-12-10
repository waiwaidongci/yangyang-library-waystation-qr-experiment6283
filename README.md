# yangyang-library-waystation-qr-experiment

巡回阅览站地图上的占位扫码提示组件进入服务后，由移动阅览站取位提示互斥熔断流程输出带桶守恒审计和停投原因的提示派发凭证。 业务对象、数据边界和运维流程见[业务说明](DOMAIN.md)。

## 本地运行

```sh
python3 --version
python3 -m unittest
python3 -m service actions
python3 -m service --db state/demo.sqlite3 demo
python3 -m service --db state/demo.sqlite3 audit
python3 -m service --db state/demo.sqlite3 snapshot state/demo-backup.sqlite3
python3 -m service inspect-snapshot state/demo-backup.sqlite3
python3 -m service --db state/live.sqlite3 serve
```

使用 Python 3.11.2。已有 pytest 的环境也可以运行 `pytest -q`。`demo` 读取 `fixtures/demo.json` 并校验每一步的响应。首次演示使用新的 SQLite 路径，下一次完整演示可换一个路径。每个业务动作都是 CLI 子命令，可用 `--input` 接收 JSON 文件或标准输入。`snapshot` 如遇同名目标会返回结构化冲突，`inspect-snapshot --sha256` 可核对预期摘要。

## 容器运行

```sh
docker compose up -d --build --wait
docker compose exec api python3 -m service demo
docker compose exec api python3 -m service audit
curl -fsS http://127.0.0.1:19912/health
docker compose down
```

Compose 默认绑定本机端口 19912，可用 `API_PORT` 覆盖。`SEARCH_DB` 指定本地 SQLite 路径，容器默认使用 `/data/service.sqlite3`。`docker compose down` 保留命名卷。容器内 CLI 和 HTTP 共享该卷。新库演示前可用 `docker compose exec api python3 -m service --db /data/second-demo.sqlite3 demo` 显式选择另一份数据库。

## 目录结构

```text
service/             业务服务包
  __main__.py       运行 python3 -m service 的入口
  cli.py            argparse 子命令及 JSON 输入
  application.py    事务分发、重试回执和审计记录
  http_api.py       ThreadingHTTPServer 接口与错误响应
  storage.py        建表、SQLite WAL 和事务管理
  maintenance.py   SQLite 快照与摘要校验命令
  snapshot.py      复制已提交状态并原子发布备份文件
  snapshot_report.py  备份完整性、摘要与表行数
  domain/           持久化业务状态、约束和计算
    dispatch.py        Issue reproducible online decisions, manage leases, and gate shadow promotion.
    editions.py        Prepare an immutable candidate edition and compare-and-swap its active head.
    events.py          Attribute feedback and report bounded samples by publication epoch.
    live_sources.py    Keep an ordered live feed with quarantined payloads and source binding epochs.
    strategy.py        Decision inputs, operator previews, and the service-specific policy.
    workflow.py        Wire the operator's actions to publication, input, and exposure transactions.
    card_trial.py      Stable card-title grouping, companion/share contamination graph, seat gate.
tests/               领域规则、持久化、HTTP 与 CLI 的回归测试（含 test_card_trial.py）
fixtures/            演示步骤及可复用业务示例输入（含 card-trial.json 牌面试验 26 步）
docs/                API、运维与业务操作步骤（含 CARD_TRIAL.md 牌面试验契约）
examples/            可执行的 HTTP 请求样例（actions.http、card-trial.http）
Dockerfile           Python 3.11.2 slim 镜像构建
compose.yaml         本机 API 服务、健康检查和 SQLite 命名卷
requirements.txt     依赖清单
pyproject.toml       Python 版本及项目元数据
Makefile             test、demo 和 run 快捷命令
```

## 操作资料

- [HTTP 接口](docs/API.md)与[HTTP 示例请求](examples/actions.http)
- [端到端演示](docs/SCENARIO.md)
- [备份与恢复](docs/OPERATIONS.md)

## 牌面标题试验（稳定分组 / 串看隔离 / 座位开场）

在二维码提示服务之上，阅览站牌面标题改版引出一组独立的领牌试验流程：同一批人
换标题再领牌仍拿原组（`text` 文字组 / `qr` 扫码组）的牌；晚到同行记录可连接
多户，同场传看导致串看过两种牌的整个连通分量退出比较；按实际到场回读，原场
与备用场座位和保留人数严格守恒，保留不足半数拒绝开场；24 人四路并发领牌、
换标题期间照常接待，p95 领牌耗时 ≤ 120ms。

```sh
python3 -m service demo --scenario fixtures/card-trial.json
python3 -m service actions | python3 -m json.tool | grep -E 'card|companion|venue'
python3 -m unittest tests.test_card_trial -v
```

完整动作契约、字段与不变量见 [牌面标题试验说明](docs/CARD_TRIAL.md)，
HTTP 样例见 [examples/card-trial.http](examples/card-trial.http)。
核心实现为 `service/domain/card_trial.py`（纯图/排座内核与 SQLite 动作层），
并已修复既有 `assign-stop-qr-prompt` 分桶把发布代际计入哈希、换标题会重洗
分组的问题（`service/domain/dispatch.py`、`service/domain/strategy.py`）。
