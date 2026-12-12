# 📡 Sims4Multiplayer 协议消息目录（v9.24）

> 借鉴: Kafka Schema Registry——集中管理消息 schema，强制兼容规则
> 传输: TCP + pickle 二进制帧（8 字节大端长度前缀 + pickle）
> 版本: PROTO_VERSION=2（1=JSON 时代, 2=pickle 帧）

## 帧格式

```
[8 字节大端长度 N][4 字节 CRC32][32 字节 HMAC-SHA256][N 字节 pickle 数据]
```

- 一包可含多帧（接收端 `while len(buf) >= 44` 循环拆帧）
- 帧上限 8MB（超限拒绝连接，防 DoS）
- v9.13: `_send_batch()` 可合并多条消息为一个 batch 帧
- v9.15: **CRC32 帧校验**（Ethernet FCS 标准）——坏帧丢弃不崩，防错解
- v9.16: **HMAC-SHA256 消息签名**（RFC 2104）——跨网防伪造/篡改
  - 握手 nonce 交换（HKDF RFC 5869 思路）→ 派生会话密钥
  - 接收端先验签（HMAC）再反序列化（Encrypt-then-MAC 顺序）
  - 未握手（hello/welcome）用 32 字节零签名占位，帧头恒 44 字节

## 消息优先级（QoS，v9.15）

借鉴 pvigier 多流分离思路，发送端分级：

| 优先级 | 值 | 消息 | 处理 |
|:-------|:---|:-----|:-----|
| 紧急 | 0 | hello/welcome/ready/travel_* | 直发，不批处理 |
| 普通 | 1 | chat/clock/money/stats/mood | 默认 |
| 低优 | 2 | sim_pos（位置）| 可 batch 合并 |



## 握手密钥交换（v9.16，跨网安全）

借鉴 HKDF（RFC 5869）思路——主密钥 → 会话密钥，双方不传输密钥：

```
1. client 生成 client_nonce（随机 16B hex）→ hello 携带
2. host 生成 host_nonce → welcome 携带
3. 双方独立派生: key = HMAC-SHA256(房间密码, client_nonce + host_nonce)
4. 之后所有帧携带 HMAC-SHA256(key, pickle数据) 签名
5. 接收端先验签再反序列化——无密钥的伪造/篡改帧被丢弃
```

- 相同输入 → 相同 key（无需传输密钥，防中间人伪造）
- 多客户端各自独立 key（`_hmac_keys[pid]`，互不通用）
- 房间无密码时 key 由 nonce 唯一决定（防重放）
## 消息总表（37 种）

### 房间/生命周期（19）
| 类型 | 方向 | 字段 | 用途 |
|:-----|:-----|:-----|:-----|
| `hello` | C→H | name, password, proto_version, client_nonce, role, room_code | 加入房间握手（v9.12 版本；v9.16 client_nonce；v9.40 角色/房间码）|
| `welcome` | H→C | player_id, proto_version, host_nonce, seat_restored, role | 分配 ID + 协议确认 + 密钥交换 + 席位恢复标记 |
| `lobby` | H→C | members, generation, save_sync_phase, start_granted, room_code | 房间状态广播 |
| `ready` | C→H | ready | 准备状态 |
| `in_lot` | C→H | in_lot | 进图状态 |
| `heartbeat` | C→H | pid | 心跳保活 |
| `leave` | C→H | - | 离开房间 |
| `kicked` | H→C | reason | 被踢 |
| `join_rejected` | H→C | reason | 加入被拒（密码错/房间码错/冷却期）|
| `version_mismatch` | H→C | client_ver, host_ver | 协议版本不兼容（v9.12）|
| `start_game` | H→C | - | 开始游戏 |
| `game_start` | H→C | - | 游戏开始广播 |
| `members` / `members_ack` | H↔C | - | 成员同步确认 |
| `lobby_join` | C→H | - | 加入请求 |
| `room_list_req` | C→H | - | 请求房间大厅列表（v9.40）|
| `room_list` | H→C | rooms | 返回 `RoomListEntry` 列表（含人数/密码/mods_hash/状态）（v9.40）|
| `spectator_join` | C→H | spectator | 切换观战身份声明（v9.40，观战者只读豁免门槛）|
| `perm_grant` | H→ALL | player_id, role | 授予/变更成员权限角色（0房主/1副房主/2成员/3观战）（v9.40）|
| `seat_reserved` | H→C | player_id, ttl, expire_ts | 断线/心跳超时 120s 席位保留通知（v9.40）|

### Mod 一致性校验与分发（7，v9.50）
| 类型 | 方向 | 字段 | 用途 |
|:-----|:-----|:-----|:-----|
| `mods_manifest_req` | C→H | - | 客机请求房主 Mod 清单 |
| `mods_manifest` | H→C | manifest (`ModManifest`) | 下发房主 `Mods/` 指纹 manifest（小文件全量 / 大文件首尾采样哈希）|
| `mods_mismatch` | C→H | missing, extra, different, manifest_hash | 客机上报本地 Mod 差异 |
| `mods_chunk_req` | C→H | rel_path | 客机请求分发缺失/不一致的 Mod |
| `mods_chunk` | H→C | rel_path, index, total, total_bytes, data | 房主流式发送 Mod 分块 |
| `mods_chunk_done` | H→C | rel_path, total_bytes, sha256 | Mod 传输完成，客机校验 SHA256 后暂存至 `Mods/SimSync_Stage/` |
| `mods_sync_done` | H→ALL | manifest_hash | 全员（非观战）Mod 一致性确认 |

### 旅行/场景切换（7）
| 类型 | 方向 | 字段 | 用途 |
|:-----|:-----|:-----|:-----|
| `travel_req` | H→C | ts | 发起旅行（双端确认）|
| `travel_ack` | C→H | ts | 确认旅行就绪 |
| `travel_go` | H→C | ts | 全员放行 |
| `travel_arrived` | C→H | player, zone_id | 抵达新场景报告（v9.11）|
| `travel_follow` | H→C | zone_id, ts | 主机旅行跟随（v9.24，HOST_ONLY）：主机 zone 变化 → 广播全员自动跟随 |
| `travel_all_arrived` | H→C | ts | 全员抵达确认（v9.11）|
| `travel_missing` | H→C | missing | 旅行超时提示（v9.11）|

> **v9.22 共同旅行增强**（S4MP 无此功能）：
> - 客机收到 `travel_req` 默认**自动确认**（`mp_travel_auto` 可关，启动器可切）
> - 进图时（in_lot False→True）且旅行锁定中**自动上报** `travel_arrived`
>   （原实现只能手动 `mp_travel_arrived`，实际对局没人输）
> - go 后 **30/60/90s 分级检查**：30/60s 广播进度（在等谁），90s 才超时解锁
> - 全员抵达后向所有客机**刷新 world_snapshot**（新场景位置/资金基准对齐）
> - `lobby` 广播与状态文件新增 `travel` 状态板（arrived/pending/auto_ack）
>
> **v9.23 旅行时钟锁定**：`travel_go` 时主机广播 `clock PAUSED` 并记住原速，
> 全员到齐 / 90s 超时后自动恢复原速——场景加载期间客机无法处理 tick，
> 锁时钟防止加载后时间漂移。
>
> **v9.23 周期状态自愈**：主机每 30s（`STATE_REFRESH_INTERVAL`）重播当前
> 时钟速度——丢失的 clock 更新由下一周期重播自愈（客机 apply 幂等）。
> 另：主线程每 tick 最多处理 `MAX_MSGS_PER_TICK=200` 条消息（防洪泛卡帧，
> 余量顺延下一 tick）；网络线程看门狗每 10s 检查线程存活，死亡自动重启。
>
> **v9.24 游戏内旅行自动跟随**（`travel_follow`，全程无需命令）：
> - 主机每 tick 检查 `services.current_zone_id()`（首读只做基线），玩家在游戏里
>   正常旅行（手机选地点/点地图/拜访）→ zone 变化即广播 `travel_follow{zone_id}`
>   并锁时钟（保存原速、广播 speed=0）
> - 客机收到后调原生 API `sim_info.send_travel_switch_to_zone_op(zone_id)` 自动
>   切同一 zone（反编译 `sims.visit_target_sim` 确认入口）；失败则提示手动旅行
> - 各端进图后走 v9.22 `auto_report_arrival` 上报，全员到齐自动恢复时钟 +
>   刷新 world_snapshot；同样有 30/60/90s 分级超时兜底
> - `mp_follow_travel` 命令可切开关（默认开）；已列入 HOST_ONLY_TYPES
>
> **v9.25 旅行代次（`_travel_gen`）**：连续旅行/快速切场景时，旧旅行的
> 30/60/90s Timer 仍挂着——新旅行开始后旧 Timer 触发会提前解锁新旅行 /
> 乱发 `travel_missing` / 错乱恢复时钟。修复：①每次旅行开始代次自增，
> Timer 捕获启动时代次，触发时代次不匹配即 no-op；②`_cancel_travel_timers`
> 在 新旅行开始 / 全员到齐 / 超时终局 / 房间重置 四处集中取消；③Timer
> 全部 daemon 化（游戏退出不被残留定时器阻塞）。`travel_go` 与
> `travel_follow` 两条路径统一走 `_start_travel_timers`。

### 同步数据（6）
| 类型 | 方向 | 字段 | 用途 |
|:-----|:-----|:-----|:-----|
| `sim_pos` | H↔C | sim_id, position \| delta \| delta_q, ts, seq | 位置同步（v9.12 量化）|
| `chat` | H↔C | from, text | 聊天 |
| `clock` | H→C | speed | 时间同步 |
| `mood` | H↔C | sim_id, mood, intensity | 心情同步 |
| `money_sync` | H↔C | funds | 金钱同步 |
| `stats_sync` | H↔C | stats | 需求/技能同步 |

### 连接健康（2）
| 类型 | 方向 | 字段 | 用途 |
|:-----|:-----|:-----|:-----|
| `ping` | H↔C | ts | 应用层 ping（v9.14 RTT 测量）|
| `pong` | H↔C | ts | ping 回包（带原时间戳 → RTT）|

### 存档传输（5）
| 类型 | 方向 | 字段 | 用途 |
|:-----|:-----|:-----|:-----|
| `save_sync_req` | H→C | - | 存档同步请求 |
| `save_sync_ack` | C→H | - | 确认同步 |
| `save_sync_done` | H→C | - | 同步完成 |
| `save_chunk` | H→C | filename, index, total, data, sha256 | 存档分块 |
| `save_chunk_done` | H→C | filename, total_bytes, sha256 | 传输完成 |
| `save_resend_req` | C→H | filename, missing | 缺块重传请求（v9.5）|

### 批处理（1）
| 类型 | 方向 | 字段 | 用途 |
|:-----|:-----|:-----|:-----|
| `batch` | H↔C | msgs | 多条消息合并帧（v9.13）|

**batch 防护（v9.21）**：
- 嵌套 `batch` 一律拒绝（防指数展开）
- `msgs` 必须是 list，条数上限 `MAX_BATCH_MSGS = 256`（超出截断）
- 展开时遵守入站队列上限，队列满则丢弃剩余

## 消息权限与流控（v9.21）

### 房主专属消息（HOST_ONLY_TYPES）
房主收到下列消息时，若 `sender_pid` 不是 0/None（即来自客机）则**直接丢弃**，
防恶意客机冒充房主踢人 / 强改时钟 / 伪造存档同步完成：

`welcome`、`kicked`、`start_game`、`clock`、`save_sync_req`、`save_chunk`、
`save_chunk_done`、`save_sync_done`、`travel_go`、`travel_all_arrived`、
`travel_missing`、`travel_follow`、`host_migrated`、`version_mismatch`、
`join_rejected`、`world_snapshot`、`lobby`、`travel_req`、`perm_grant`、
`seat_reserved`、`room_list`、`mods_manifest`、`mods_chunk`、
`mods_chunk_done`、`mods_sync_done`

> v9.22 修复：原列表中 `clock_sync` 是笔误（线上消息类型为 `clock`）——
> 白名单此前从未对时钟消息生效，恶意客机可改主机时间。

### 握手前帧上限（v9.22）
会话密钥派生**之前**的连接（未认证态）只接受 **≤4KB** 的帧（`_PRE_AUTH_MAX_FRAME`），
超大帧直接丢弃并记日志。说明：消息类型须反序列化后才能看到，类型白名单挡不住
pickle 反序列化本身；大小上限才能限制注入载荷规模。语义级防护由 HOST_ONLY
白名单在 `_process_incoming` 兜底。完整修复需协议 v3 将消息类型提升到帧头明文区。

### 会话密钥生命周期（v9.22 更新）
- host 的 `host_nonce` **按连接独立生成**（`_conn_nonces[pid]`）——原实现用模块级
  全局 `_my_nonce`，两客机并发握手时后一个连接覆盖前一个的 nonce，先完成握手的
  客机派生出错误 key → HMAC mismatch 静默丢帧
- 客机端验签修复：原实现查 `_hmac_keys.get(None)` 恒为空 → 客机对主机帧的
  HMAC 验证从未真正生效；现按本机 `player_id` 查 key
- `_hmac_keys[pid]` 与 `_conn_nonces[pid]` 在断开 / 踢旧接新时同步清理

### 流控上限
| 常量 | 值 | 作用 |
|:-----|:---|:-----|
| `MAX_FRAME_SIZE` | 8 MB | 单帧上限（v9.3，防超大帧内存 DoS）|
| `MAX_BATCH_MSGS` | 256 | 单个 batch 最多展开条数（v9.21）|
| `MAX_INCOMING_QUEUE` | 4096 | 入站队列上限，超限丢新消息并记日志（v9.21）|
| `MAX_RELEASED_PIDS` | 64 | player_id 复用池上限（v9.21）|

### 帧写入串行化（v9.21）
一帧由两次 `sendall`（44 字节帧头 + pickle 数据）写出，多线程并发发往同一
socket 会交错拼出撕裂帧（收端 CRC/HMAC 失败静默丢帧）。`_send_json` 按
socket 粒度加锁（`_get_send_lock`），连接结束时 `_drop_send_lock` 清理。

## 版本兼容规则

| 版本 | 变更 |
|:-----|:-----|
| 2 (当前) | pickle 帧 + proto_version + player_id 复用 + 位置量化 + batch |
| 1 | JSON 行协议（旧，不再兼容）|

**规则**：PROTO_VERSION 不匹配 → hello 被拒（version_mismatch），客户端提示更新。

> v9.21 的强化均为**同协议版本内的收端校验与流控**（不改帧格式、不改消息语义），
> 因此 `PROTO_VERSION` 保持 2，与 v9.20.x 客户端互通。

| `world_snapshot` | host→client | 登录/重连全量或增量快照（clock_speed/positions/funds，支持 `incremental` diff 与消息级 zlib `_z` 压缩）|

### v9.80 网络与性能增强（同 PROTO_VERSION=2 内兼容演进）
- **真 QoS 合批**：`prio >= 2`（如 `sim_pos`）进入 `_pending_low` 缓冲，每 100ms 由 `_flush_low_prio()` 合并为 `batch` 发送。
- **周期绝对坐标重同步（N-9）**：`sync.py` 每 150 帧强制发一次绝对 `position`，防止 `delta_q` 累加漂移。
- **消息级 zlib 压缩**：超过 `COMPRESS_THRESHOLD=512` 字节的大载荷（`world_snapshot`/`stats_sync`/`lobby`/`mods_manifest`）压缩为 `{"type", "_z": bytes}`，收端先验 `HOST_ONLY_TYPES` 再解压（限 `MAX_FRAME_SIZE` 防 zip 炸弹）。
- **增量 `world_snapshot` 与重连重对齐**：新接入/重连全量下发 `world_snapshot` + 重置位置基准 + 续传挂起存档/权限状态；后续按变更字段发 `incremental=True` diff。
