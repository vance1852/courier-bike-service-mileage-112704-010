# 设备资料

devices.json 是端点及设备能力，policy.json 是现场已有合同，observations.ndjson 每行是一条合成原始记录。seq 连续递增表示回放顺序，独立于实际发生时间。device 表示事件来源，kind 是类型，refs 是先前观测的序号。

回放端只在回环地址侦听。GET /devices 返回设备表。GET /observations?after=0&limit=16 返回游标之后的记录。POST /intents 以 JSON 接收 device、id 和 action。202 表示回放通道收到命令，实际设备动作以原始观测为依据。

mount 的 install 标识本次轮组物理关系，size 指轮径表。pulse 是闭起开止的累计跨度及起止计数，计数回卷同一个 boot 才可用。stand 支持区间内悬空，geo 给实际车体移动的范围和可信度，不含真实位置。slip 描述部分区间可能的轮胎空转，维修人可核定可用证据。shift 为骑手占用车辆区间。review 指明实物检查及其覆盖的安装/维修期，statement 是当期向骑手确认的历史凭据。相交跨度需核对活动而不按事件条数加总。

## 台账接入约定

新增内核与 HTTP 接口见 [README.md](README.md)。要点是：

* `seq` 是接收/回放顺序，不是物理发生时间；补送事件应分配新 seq，并保留旧的 `from/until` 或 `arrived`。
* 脉冲换算距离为 `(end-start 按 modulus 回卷) × policy.circumference[mount.size]`；轮径 profile 变更按脉冲物理开始时间取当时值。
* 脉冲只证明轮组转动。全程被 `raised:true` 的 stand 区间覆盖时记为已证实零移动；只有 geo/review 等车体证据时才给有效距离。
* 冲突区间保留 `proven_lower_m`、`possible_upper_m` 和 `missing_evidence`。无记录为 `no_evidence`/unknown，不能写成零。
* review 只有在 `frame`（必要时含 `location`）、`install`、`covered` 时间范围均匹配问题区间时才形成恢复范围。
* `POST /events`、`/readings`、`/pulse`、`/stand-switch`、`/reviews`、`/service-orders`、`/release`、`/onboarding` 均在回环地址提供；带 `id/event_id` 的写入幂等。
