# 轮速设备里程与保养接续

Python 3.11 标准库实现的本地设备接入与证据台账。项目在原有 NDJSON 回放端之外增加了：

- 脉冲计数、回卷、轮径和 `install/boot` 归属核对；
- 支架悬空、Geo 合成位移区间、打滑标记和维修复检的证据分级；
- 班次/骑手里程、原 statement 独立验算和补送后的自然更正；
- 可证明下界、可能上界、证据缺口和“无记录 ≠ 证实零移动”；
- 保养阈值、打滑复检单、维修后新周期和回站优先级；
- 幂等事件接入、NDJSON 本地持久化，以及新车/轮组/班组初始化。

## 快速开始

```bash
python3 bench.py                 # 读取内置资料摘要
python3 bench.py --report        # 中文核对报告
python3 bench.py --report --json # 完整机器可读台账
python3 -m unittest discover -s tests -v
```

启动本地服务：

```bash
python3 bench.py --listen 8765
# 需要把 POST 事件持久化到本地：
python3 bench.py --listen 8765 --state state/inbox.ndjson
```

服务只监听 `127.0.0.1`。原有回放接口和 `POST /intents` 的 `202 received-only` 行为保持不变。

## 内置资料应该读出的结论

运行 `python3 bench.py --report` 可看到：

- seq 3：`231 -> 9`，front 设备 modulus 256，回卷后 34 脉冲 × 1.6 m = 54.4 m，与 Geo `51–56 m` 相符。
- seq 6：同样算出 100.8 m 轮速当量，但区间完全被 `raised:true` 支架记录覆盖，状态为 `excluded_idle`，有效距离是已证实的 `0 m`，不得抬高使用量。
- seq 7：轮速当量 54.4 m 与 Geo `10–42 m` 冲突且有打滑记录；seq 14 按同车体 F4、同 install M1、覆盖 `[50,68]` 的复检核定为 `18–20 m`，冲突由物理复检收口。
- seq 10 的骑手凭据 `61–98 m` 可只按其 refs 重算得到，结论为 `matches:true`；原凭据作为已发出记录保留。
- seq 13 是 `arrived:101` 的补送旧脉冲，物理区间 `[69,70]` 仍属于 J-1，而不是按接收顺序落入 J-2。它只有脉冲证据，轮速当量 4.8 m，状态为 `movement_unconfirmed`。
- 按当前全部证据重算 J-1：已核定 `69–76 m`；加入待补 seq 13 后的可能区间为 `69–80.8 m`。更正对象自然是 J-1。
- policy 中上次已核定基线为 F4 / 920 m / 阈值 1000 m。只看 seq 1–10 时，总量为 `981–1018 m`，跨阈值且不能证明是否已超；应暂缓/圈定 J-1 待补区间。
- seq 15 是 F4 / M2 的 `ready-after-service` 复检，开启 baseline 0 的新保养周期。它不追溯改写 policy 中 920 m 的已核定上次服务，也不覆盖旧周期。
- J-2 的 seq 17 算出 32 m 轮速当量，但缺少 Geo/复检，因此 `verified_m:null`、可能上界 32 m，不能当成已确认骑手里程，也不能据此把里程台账标为完全结清。

## 证据规则

每个脉冲段输出：

```jsonc
{
  "frame": "F4",
  "install": "M1",
  "boot": 2,
  "interval": [50, 68],
  "pulses": 34,
  "wheel_distance_m": 54.4,
  "status": "reviewed_distance",
  "effective_m": {"min": 18, "max": 20, "basis": "review:14"},
  "proven_lower_m": 18,
  "possible_upper_m": 20,
  "stationary_proven": false,
  "missing_evidence": []
}
```

状态含义：

| 状态 | 含义 |
| --- | --- |
| `corroborated_range` | Geo 给出车体真实移动区间，且轮速当量不冲突 |
| `conflicted_range` | Geo、轮速或打滑证据冲突；保留下界/上界并等待复检 |
| `reviewed_distance` | 维修复检按匹配的车体、install 和时间覆盖范围核定距离 |
| `excluded_idle` | 支架/举升证据证明全程悬空或静止，计为已证实 0 |
| `movement_unconfirmed` | 只有脉冲；轮转当量可算，但车体真实位移未证实 |
| `attribution_error` | install、车体、boot、计数器或轮径资料无法归属 |
| `no_evidence` | 已结束班次没有可用记录；未知，不是 0 |
| `proven_stationary` | 有支架或权威零距离证据证明未移动 |

端点不一致但相交的区间不会按事件条数相加；台账会标记 `overlapping_intervals_not_summed`，并把总上界置为不足，要求补端点或分摊证据。

## HTTP 接口

只读：

- `GET /devices`
- `GET /policy`
- `GET /observations?after=0&limit=16`
- `GET /report?bike=F4&as_of=160`
- `GET /report?bike=F4&known_by_seq=10`：只按某个接收序号之前可见的资料重算
- `GET /bikes`
- `GET /shifts?ref=J-1`
- `GET /rider?shift=J-1`
- `GET /statements?seq=10`
- `GET /corrections?shift=J-1`
- `GET /orders?bike=F4`
- `GET /maintenance`

写入：

- `POST /events` / `/observations` / `/readings`：单条事件、事件数组或 `{"events":[...]}`
- `POST /pulse`
- `POST /stand-switch`
- `POST /reviews`
- `POST /service-orders`
- `POST /corrections`：为指定班次生成并幂等保存更正凭据
- `POST /release`：按当前证据办理放行；未消除的保养/维修或当前周期证据缺口返回 `409`。早于最近 service cycle 的旧班次更正会保留为 non-blocking historical correction。
- `GET /releases?bike=F4`
- `POST /onboarding`
- `POST /intents`：保留原协议，始终只表示回放通道 received-only

事件可带 `id` 或 `event_id`；重复 ID 幂等返回原记录。补送旧物理区间时应给新的接收 `seq`（或让服务端分配 seq），并保留旧的 `from/until/arrived`，内核会按物理区间和 install/boot 重算。

示例：

```bash
curl -s http://127.0.0.1:8765/rider?shift=J-2 | python3 -m json.tool

curl -s -X POST http://127.0.0.1:8765/readings \
  -H 'Content-Type: application/json' \
  -d '{
    "id":"geo-J2",
    "device":"geo",
    "kind":"distance",
    "frame":"F4",
    "from":121,"until":159,
    "min_m":31,"max_m":33
  }'
```

## 复检恢复范围

打滑/维修案件只有在以下三项均匹配时才自动关闭并给出恢复范围：

1. 物理车体/位置：`frame`，如有 `location` 也必须一致；
2. 设备/轮组关系： review 的 `install` 与案件一致；
3. 时间范围：review 的 `covered` 包含打滑/问题区间。

错误 install、`covered` 只覆盖部分区间或物理车体不同的复检不会关闭案件。距离总量只有在 review 的 `covered` 与累计区间同界时直接归段；更宽或更窄的复检会作为独立证据区间，避免把整段距离错配。

## 保养与放行

每个车体输出多个 service cycle：

- policy.previous 是不可被新设备低计数覆盖的已核定基线；
- `ready-after-service` review 可关闭旧周期并开启新的 `service_m/verified_m` 基线；
- `threshold_assessment.status` 可能是：
  - `definitely_over`：可证明下界已过阈值，必须暂缓并保养；
  - `boundary_uncertain`：下界未过、可能上界越线；`boundary_segment_seqs` 和 `pending_segments` 圈定待补行程；
  - `upper_unknown`：存在没有有限上界的区间，不能因算不出里程而放行；
  - `within_all_possible_bounds`：所有可能上界仍低于阈值；
  - `cycle_not_started`：放行时点在周期/班次开始前，无记录不按事后缺口处理。

已结束班次证据未结清会形成 evidence hold；未开始或进行中的班次标记为 `scheduled/in_progress`，允许先放行但要求班后核对。

## 重复办理新车、轮组和班组

Python API：

```python
from fleetledger import build_report

report = build_report(observations, policy, devices, as_of=0)
```

也可用 onboarding 资料生成 mount/shift 事件：

```bash
python3 bench.py --scene examples/new_fleet.ndjson --report --bike N9
python3 bench.py --onboard examples/onboarding.json
python3 bench.py --onboard examples/onboarding.json --state state/inbox.ndjson
```

或通过 HTTP：

```bash
curl -s -X POST http://127.0.0.1:8765/onboarding \
  -H 'Content-Type: application/json' \
  -d @examples/onboarding.json
```

轮径重新录入可发送 `kind:"wheel_profile"` / `"wheel_size"` 事件并带 `install`、`at`、`size` 或 `circumference_m`。内核按脉冲物理开始时间选择当时有效的轮径；如果轮径在同一个脉冲累计区间内变更且没有分时段计数，会标记 `circumference_changed_inside_pulse_span`，不做唯一换算。

## 主要模块

- `fleetledger.py`：纯函数式资料加载与 `FleetLedger` 证据/保养内核；
- `ingest.py`：幂等 NDJSON 事件存储和 onboarding；
- `bench.py`：CLI、原回放接口和新增 JSON API；
- `tests/`：原有 HTTP/资料测试，以及里程证据、复检范围、保养边界、API 持久化测试。
