# 牌面标题试验：稳定分组、串看隔离与座位开场

巡回阅览站把自助取位提示做成两种牌：**文字组**（`text`，原场文字标题牌）与
**扫码组**（`qr`，二维码提示牌）。运营期间只更换牌上的标题（标题代际
`title revision`），不改变两组牌的身份。本模块修复了“换标题后同一批人被重新
分组”的问题，并补齐了同行关系图、串看污染隔离、场地座位守恒与半数开场闸门。

实现位于 [`service/domain/card_trial.py`](../service/domain/card_trial.py)，
通过统一动作框架暴露为 CLI 子命令与 `POST /v1/actions/{action}`；
可执行演示见 [`fixtures/card-trial.json`](../fixtures/card-trial.json)
（`python3 -m service demo --scenario fixtures/card-trial.json`，26 步全部
带响应核对），回归与 24 人/四路/120ms 性能测试见
[`tests/test_card_trial.py`](../tests/test_card_trial.py)。

## 业务规则（与需求逐条对应）

1. **换标题不换组。** 读者首次领牌时把 `(scope, reader) -> arm` 持久化到
   `card_group`，之后任何标题代际的再次领牌都返回同一 `arm` 与同一组牌；
   未显式指定组别时，初始组别由只含稳定身份的
   `blake2s(salt|scope|reader) % 10000` 决定，哈希输入**不含**标题/版本。
   旧的 `assign-stop-qr-prompt` 分桶也曾把 `edition` 放进哈希，标题代际一
   变就会重洗人群；已改为只对 `scope:reader` 稳定键取桶
   （`strategy.stable_bucket`，见
   `tests/test_card_trial.py::ExistingServiceGroupingFixTests`）。
2. **晚到同行记录连接多户。** `record-companions` 一次可提交多名同行者，
   每名成员可带 `family`（户）；记录以 `link_id` 幂等落库，在图中生成连接边。
   同一 `family` 的成员还会通过“户边”连通，因此一条晚到记录把 `house-0` 与
   `house-2` 接起来时，两户的所有人属于同一个连通分量（整拨人）。
3. **串看两种牌，整拨退出比较。** `record-card-pass` 记录同场传看
   （`from -> to` 及牌种 `variant`，缺省时按出示者最近一张牌推导）。图由
   同行边、传看边、户边构成；任何成员同时见过 `text` 与 `qr`（自己的牌加
   传看记录）即 `crossed`，其所在连通分量标记 `tainted`，分量内**全部**读者
   进入 `excluded`，不进入比较样本。晚到记录在每次回读时参与重建，所以后到
   的连线会追溯合并此前的分量。
4. **实际到场回读。** `record-arrivals` 是到场权威回读（`arrived:false` 表示
   登记未到）；没有到场记录但实际领过牌的读者按 `card_collection` 计为到场。
   样本只来自到场读者。
5. **原场省座、备用场保样本、座位有限。** 场地配置为 `original`（原场）与
   `backup`（备用场），各有 `seats`（允许 0）。排座按
   `(到场时间, reader)` 确定性排序：优先本人回读场地，然后原场，再溢出到
   备用场；没有座位的合格读者记为 `unseated`。
6. **回读三件套与守恒。** `read-venue-layout`（别名 `venue-readback`、
   `plan-card-session` 等）返回 `layout`（排场：每场地座位/占用/具体座号与
   人员）、`sample_count`（入样人数，等同 `retained`/`seats_used`）、
   `backup_seats`（备用座数）。硬性不变量：
   `retained == Σ venue.occupied == len(assignments)`，一人一座、座号不
   重复、不超容量；在边际受座约束时，备用座每 +1 恰好多留 1 人，每 -1
   恰好少留 1 人（测试覆盖 0/4/8 座与 7 座回退）。
7. **能留半数才开场。** 闸门默认 `gate_ratio_bp=5000`，
   `required = ceil(arrived * 5000 / 10000)`（24 人需 12）。
   `open-card-session` 在 `retained < required` 时返回
   `409 half_retention_gate` 且不改变会话状态；通过后写入 `card_session`，
   重复开场返回 `already_open:true`。污染排除与无座都会减少 `retained`，
   因此串看规模过大时即使座位充足也不能开场。
8. **换场不洗污染。** 污染集合按读者/分量计算，与 `venue` 无关；
   `move-card-reader` / `assign-card-venue` 把串看读者调到备用场后，
   `read-card-sample` 仍不包含他们。
9. **并发与时延。** 领牌动作是短事务（每请求独立连接、`BEGIN IMMEDIATE`、
   WAL `synchronous=NORMAL`），领牌记录按 `(scope,reader,revision)` 与
   确定性 `card_id` 幂等。测试以 24 名读者、4 线程并发领牌并在中途并发发布
   标题，分别在进程内 `Application.dispatch` 与真实 `ThreadingHTTPServer`
   上断言 p95 ≤ 120ms（本机实测约 10–15ms）。

## 动作一览

所有动作都接受统一 JSON 入参；除 `scope` 外的标识遵循仓库既有规则
（`^[a-z0-9][a-z0-9._-]{0,63}$`）。多数动作用多个别名注册，CLI
`python3 -m service actions` 与 `GET /v1/actions` 可查全量。

| 动作（首选名） | 作用 | 关键入参 | 关键返回 |
| --- | --- | --- | --- |
| `configure-card-trial` | 配置分组比例/闸门与场地名册（`venues` 全量替换） | `scope`, `qr_share_bp?`, `gate_ratio_bp?`, `venues:[{venue,kind:original\|backup,seats}]` | `original_seats`, `backup_seats`, `venues` |
| `configure-card-venues` | 同上的场地别名入口 | 同上 | 同上 |
| `publish-card-title` | 发布下一标题代际（换标题） | `scope`, `title`, `at?`, `name?` | `revision`, `title`, `active` |
| `register-card-reader` / `register-card-readers` | 登记读者与户；可直接指定 `arm`（含中文别名） | `scope`, `reader`, `family`/`household`, `arm`/`group` | `registered`, `arm` |
| `record-arrivals` / `record-card-arrival` | 实际到场回读（批量/单条） | `scope`, `arrivals:[{reader,at,venue,route,arrived}]` | `recorded`, `arrived` |
| `record-companions` | 晚到同行记录，连接多人/多户 | `scope`, `at`, `venue?`, `link_id?`, `members:[reader\|{reader,family}]` | `link_id`, `edges`, `households` |
| `link-card-companions` | 两两同行边 | `scope`, `a`/`reader_a`, `b`/`reader_b`, `family_a?`, `family_b?` | 同上 |
| `record-card-pass` | 同场传看/串看事件 | `scope`, `at`, `venue`, `from`, `to`, `variant?`/`arm?`/`card_id?`, `share_id?` | `variant`, `share_id` |
| `issue-reading-card`（别名 `issue-card`、`assign-reading-card`、`collect-card` 等） | 领牌：稳定分组 + 写牌凭证 | `scope`, `reader`, `at?`, `route?`, `venue?`, `revision?`, `arm?` | `arm`/`group`, `title_revision`, `card_id`, `stable`, `reused` |
| `read-venue-layout` | 回读排场、入样人数、备用座数与闸门 | `scope`, `at?`, `gate_ratio_bp?` | `layout`, `backup_seats`, `arrived`, `excluded_count`, `sample_count`/`retained`, `gate`, `can_open` |
| `open-card-session`（别名 `start-card-session`） | 半数闸门通过后开场 | `scope`, `at?` | 同 layout 外加 `opened`, `already_open`, `status:"open"` |
| `read-card-sample`（别名 `sample-card-readers`） | 最终比较样本（仅到场、未污染、已排座） | `scope`, `at?`, `arm?`, `limit?` | `items`, `count`, `arms`, `excluded` |
| `inspect-card-graph` | 连通分量、见过的牌种、交叉者与排除集 | `scope` | `components`, `seen_variants`, `crossed`, `excluded`, `edges` |
| `move-card-reader`（别名 `assign-card-venue`） | 读者换场（不改变污染判定） | `scope`, `reader`, `venue`, `at?` | `moved`, `venue` |

中文组别别名在入参中可用：`文字`/`文字组`/`text`/`plain` → `text`；
`扫码`/`扫码组`/`二维码`/`qr`/`scan` → `qr`。场地别名：
`main`/`原场`/`主场` → `original`；`backup`/`overflow`/`备用场`/`备场` → `backup`。

## 命令行示例

```sh
python3 -m service --db state/card.sqlite3 configure-card-trial \
  --json '{"scope":"fair","gate_ratio_bp":5000,"venues":[
    {"venue":"main","kind":"original","seats":24},
    {"venue":"backup","kind":"backup","seats":8}]}'

python3 -m service --db state/card.sqlite3 publish-card-title \
  --json '{"scope":"fair","title":"只改了标题的新牌面","at":120}'

python3 -m service --db state/card.sqlite3 issue-reading-card \
  --json '{"scope":"fair","reader":"r01","at":201,"route":"lane-2"}'

python3 -m service --db state/card.sqlite3 read-venue-layout \
  --json '{"scope":"fair","at":300}'

python3 -m service --db state/card.sqlite3 open-card-session \
  --json '{"scope":"fair","at":310}'
```

HTTP 与 CLI 共用同一 SQLite 文件与同一事务/审计框架；写动作同样支持
`Idempotency-Key`（仅对声明可重放的动作生效，本模块的写动作均已加入
`REPLAY_ACTIONS`，且领域层另有 `(scope,reader,revision)` 幂等）。

## 错误码

| 状态 | code | 触发 |
| --- | --- | --- |
| 400 | `invalid_json` | JSON 解析失败（传输层） |
| 404 | `unknown_action` / `unknown_title_revision` / `unknown_card` | 动作或前置对象不存在 |
| 409 | `half_retention_gate` | 可保留人数不足到场半数，拒绝开场 |
| 409 | `record_clash` / `request_conflict` / `state_conflict` | 事件 id 复用且内容变化、幂等键冲突、唯一约束冲突 |
| 422 | `invalid_action_input` | 字段类型/范围/标识符/枚举非法（含 `ValueError`） |
| 503 | `database_busy` | SQLite 写锁等待超时，可重试 |

业务拒绝整体回滚当前事务，不写审计与回执（与既有服务一致）。
