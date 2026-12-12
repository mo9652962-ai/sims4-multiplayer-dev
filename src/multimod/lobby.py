# -*- coding: utf-8 -*-
"""Sims4Multiplayer M3d - 房间系统（Lobby，对齐 S4MP 多人联机）

功能（用户需求 2026-08-04）:
1. 房间列表：房主创建房间后在列表；加入者看到自己 + 所有成员
2. 准备机制：房主等所有人准备就绪才能进入下一步
3. 存档同步：非房主全准备 → 房主可同步存档 → 同步完成所有人有"开始游戏"
4. 进图门槛：房主进家庭地段时若有人未进 → 通知等人齐，不能开始
5. 时间由房主操控（M3c 已实现）

协议（JSON over TCP）:
- 客户端→主机: hello {name}              连接握手（带玩家名）
- 主机→客户端: welcome {player_id}       分配 ID
- 主机→所有:  lobby {members:[...]}       房间状态广播（成员/准备/进图）
- 客户端→主机: ready {ready: bool}       准备/取消
- 客户端→主机: in_lot {in_lot: bool}     报告进入/离开家庭地段
- 主机→客户端: save_sync_req             请求确认存档同步
- 客户端→主机: save_sync_ack {ok}        确认
- 主机→所有:  save_sync_done             存档同步完成（所有人可开始）
- 主机→所有:  start_game                 开始游戏（全部进地段）

成员状态: {player_id, name, ip, ready, in_lot, is_host}
"""

import hashlib
import json
import os
import random  # v9.4: 重连退避 jitter（研究: 防 thundering herd）
import re
import socket
import time
import threading
import hmac as _hmac_mod  # v9.25: 密码时序安全比对

import sims4.commands

from multimod import network
from multimod.v10_data_structures import (
    ROLE_HOST,
    ROLE_SUBHOST,
    ROLE_MEMBER,
    ROLE_SPECTATOR,
    RoomMember,
    RoomSettings,
    RoomListEntry,
    RoomSnapshot,
)

# ============ 配置 ============
# 房间状态文件（启动器 GUI 轮询读取显示房间列表）
LOBBY_STATE_PATH = network.LOBBY_STATE_PATH

# ============ 全局状态 ============
# members: {player_id: {name, ip, ready, in_lot, is_host, online, last_seen}}
_members = {}
_save_sync_phase = "idle"   # idle | waiting_ack | done
_state_lock = threading.Lock()  # v9.11: state 文件写锁（并发写安全）
_members_lock = threading.Lock()  # v9.26: 成员 dict 检查-修改原子化（Gemini 架构审查 #3）
_reconnect_lock = threading.Lock()  # v9.30 M-3: 重连防重入原子锁
_travel_lock = threading.Lock()     # v9.30 H-3: 旅行状态锁
_save_sync_acks = set()
_start_granted = False       # 存档同步完成后所有成员获得开始权
_player_name = "玩家"
_last_broadcast_state = None
_reconnect_in_progress = False  # v9.20.4: 重连循环防重入（断线风暴时避免循环叠加）
_heartbeat_running = False      # v9.30 M-1: 心跳线程防重入
_room_generation = 0            # v9.40 M-2: 成员表代次（防迁移脑裂）
_reserved_seats = {}            # v9.40: (room_code, name) -> {player_id, name, expire_ts, member_snapshot}
SEAT_RESERVE_SECONDS = 120
_kicked_bans = {}               # v9.40: key(ip/name) -> expire_ts（被踢 60s 冷却）
_hello_fail_counts = {}         # v9.30 S-8: pid -> 失败次数
_HELLO_FAIL_LIMIT = 5
_addrs_cache = ""               # v9.30 M-7: 本机地址缓存
_addrs_ts = 0.0
_require_mods_match = False     # v9.50: 是否启用 mod 一致性拦截
_room_settings = RoomSettings()
ROOM_PERSIST_PATH = os.path.join(
    os.path.dirname(LOBBY_STATE_PATH), "mp_room_persist.json"
)

# M3d 增强（十轮研究 2026-08-04）:
# - 房间码: 房主建房生成 6 位短码，加入者输码免输 IP
# - 心跳: 每 5s 客户端 ping，host 记录 last_seen，>15s 标记离线
# - 离开/踢人/转交: 房主权限
ROOM_CODE = ""
ROOM_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 去易混淆字符
HEARTBEAT_INTERVAL = 5.0    # 客户端心跳间隔（秒）
HEARTBEAT_TIMEOUT = 15.0    # 超过该时间未收到心跳 → 标记离线
_last_heartbeat_ts = 0

# 房间可见性（十轮研究: 公开/好友/私密 - flackr/lobby 模式）
ROOM_VISIBILITY = "public"   # public | private（好友模式简化合并到 private 用 IP 限制）

# v9.0: 聊天历史（最近 20 条，启动器聊天页读取；研究: 状态文件轮询模式）
_chat_history = []


def add_chat(from_name, text):
    """追加聊天记录（网络收到或本机发送时调用）"""
    global _chat_history
    try:
        _chat_history.append({"from": from_name, "text": str(text)[:200],
                              "ts": time.strftime("%H:%M:%S")})
        if len(_chat_history) > 20:
            _chat_history = _chat_history[-20:]
        _write_state_file()
    except Exception:
        pass
ROOM_PASSWORD = ""           # private 房间的加入密码（4-8 位）
MAX_PLAYERS = 8              # v9.25: 房间人数上限（防恶意握手内存膨胀）


def _gen_room_code():
    """生成 6 位房间码（去易混淆字符 I/O/0/1）"""
    import random
    return "".join(random.choice(ROOM_CODE_ALPHABET) for _ in range(6))


def _get_player_name():
    global _player_name
    # v9.16: 优先读启动器配置的玩家名（用户自定义昵称）——没有才用电脑名
    try:
        cfg = network._load_launcher_config()
        if cfg and cfg.get("name"):
            _player_name = str(cfg["name"])[:16]
            return _player_name
    except Exception:
        pass
    try:
        import socket
        _player_name = socket.gethostname()
    except Exception:
        pass
    return _player_name


def _collect_local_addrs():
    """收集本机所有局域网地址（v9.30 M-7: 60s 缓存 + socket finally 关闭）。"""
    global _addrs_cache, _addrs_ts
    now = time.time()
    if _addrs_cache and (now - _addrs_ts) < 60.0:
        return _addrs_cache
    try:
        import socket as _s
        addrs = set()
        try:
            hostname = _s.gethostname()
            for info in _s.getaddrinfo(hostname, None):
                ip = info[4][0]
                if ip and not ip.startswith("127.") and ":" not in ip:
                    addrs.add(ip)
        except Exception:
            pass
        s = None
        try:
            s = _s.socket(_s.AF_INET, _s.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            addrs.add(s.getsockname()[0])
        except Exception:
            pass
        finally:
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
        _addrs_cache = ";".join(sorted(addrs))
        _addrs_ts = now
        return _addrs_cache
    except Exception:
        return ""


def _members_snapshot():
    """v9.30 H-9: 线程安全地读取成员列表快照。"""
    with _members_lock:
        return [dict(m) for m in _members.values()]


def is_spectator(player_id):
    """v9.40: 判断某成员是否为观战者。"""
    with _members_lock:
        m = _members.get(player_id)
        if not m:
            return False
        return int(m.get("role", ROLE_MEMBER)) == ROLE_SPECTATOR


def can_manage_room(player_id):
    """v9.40: 房主(0)或副房主(ROLE_SUBHOST)拥有房间管理权限。"""
    with _members_lock:
        m = _members.get(player_id)
        if not m:
            return player_id == 0
        if m.get("is_host"):
            return True
        return int(m.get("role", ROLE_MEMBER)) <= ROLE_SUBHOST


def _expire_reserved_seats():
    """清理过期的席位保留记录，并将释放的 pid 放回复用池。"""
    now = time.time()
    for key in list(_reserved_seats.keys()):
        entry = _reserved_seats.get(key)
        if not entry or entry.get("expire_ts", 0) <= now:
            removed = _reserved_seats.pop(key, None)
            if removed and removed.get("player_id") not in (None, 0):
                try:
                    network._release_pid(removed["player_id"])
                except Exception:
                    pass


def save_room_settings():
    """v9.40: 原子持久化房间设置（mp_room_persist.json，密码永不落盘）。"""
    try:
        d = _room_settings.to_dict()
        d["room_code"] = ROOM_CODE or d.get("room_code", "")
        d["visibility"] = ROOM_VISIBILITY or d.get("visibility", "public")
        if not d.get("max_players"):
            d["max_players"] = MAX_PLAYERS
        d["generation"] = _room_generation
        os.makedirs(os.path.dirname(ROOM_PERSIST_PATH), exist_ok=True)
        tmp = ROOM_PERSIST_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        os.replace(tmp, ROOM_PERSIST_PATH)
    except Exception as e:
        network._log("save room settings error: {}".format(e))


def load_room_settings():
    """v9.40: 读取持久化房间设置。"""
    try:
        if not os.path.exists(ROOM_PERSIST_PATH):
            return None
        with open(ROOM_PERSIST_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return RoomSettings.from_dict(data)
    except Exception:
        return None


def _connection_health():
    """v9.23: 当前连接健康摘要（RTT + 质量评级，None=未测量）"""
    try:
        rtt = network.get_rtt_ms()
        return {"rtt_ms": (round(rtt, 1) if rtt is not None else None),
                "label": network.get_health_label()}
    except Exception:
        return {"rtt_ms": None, "label": "未测量"}


def _write_state_file():
    """写房间状态到文件（启动器 GUI 轮询读取，v9.30 H-9/L-2: 持锁快照 + 纯 os.replace）。"""
    try:
        members_snap = _members_snapshot()
        state = {
            "ts": time.time(),
            "is_host": network._is_host,
            "my_player_id": network._my_player_id,
            "members": members_snap,
            "generation": _room_generation,
            "reserved_seats": len(_reserved_seats),
            "save_sync_phase": _save_sync_phase,
            "start_granted": _start_granted,
            "room_code": ROOM_CODE,
            "room_visibility": ROOM_VISIBILITY,
            # v9.20: 本机多地址（IPv4+IPv6 分号分隔，借鉴 S4MP room_code 格式）
            "room_addr": _collect_local_addrs(),
            "chat": _chat_history,  # v9.0: 聊天历史（启动器聊天页读取）
            # v9.23: 连接健康（RTT + 质量评级，启动器房间页显示）
            "health": _connection_health(),
            # v9.22: 旅行状态板（启动器房间页显示谁已抵达/待抵达）
            "travel": _travel_board if _travel_board is not None else {
                "active": _travel_active,
                "auto_ack": _travel_auto_ack,
                "follow": _follow_travel,
                "arrived": [m.get("name", m.get("player_id")) for m in members_snap
                            if m.get("player_id") in _travel_arrived],
                "pending": [m.get("name", m.get("player_id")) for m in members_snap
                            if m.get("player_id") not in _travel_arrived],
            },
        }
        # v7.0: 加入者附加局域网发现的房间（启动器"发现房间"功能）
        if not network._is_host:
            try:
                state["discovered_rooms"] = network.get_discovered_rooms()
            except Exception:
                pass
        with _state_lock:
            os.makedirs(os.path.dirname(LOBBY_STATE_PATH), exist_ok=True)
            tmp = LOBBY_STATE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
            os.replace(tmp, LOBBY_STATE_PATH)
    except Exception as e:
        network._log("lobby state write error: {}".format(e))


def _broadcast_state():
    """广播房间状态（主机 → 所有客户端，持锁快照 + generation 代次）"""
    global _last_broadcast_state
    try:
        members_snap = _members_snapshot()
        payload = {"type": "lobby", "members": members_snap,
                   "generation": _room_generation,
                   "save_sync_phase": _save_sync_phase, "start_granted": _start_granted,
                   "room_code": ROOM_CODE, "room_visibility": ROOM_VISIBILITY,
                   # v9.22: 旅行状态板随房间状态广播（客机启动器同步显示）
                   "travel": {"active": _travel_active, "auto_ack": _travel_auto_ack,
                              "follow": _follow_travel,
                              "arrived": [m.get("name", m.get("player_id")) for m in members_snap
                                          if m.get("player_id") in _travel_arrived],
                              "pending": [m.get("name", m.get("player_id")) for m in members_snap
                                          if m.get("player_id") not in _travel_arrived]}}
        if network._is_host:
            network._broadcast(payload)
        else:
            if network._client_socket is not None:
                network._send_json(network._client_socket, payload)
        _write_state_file()
    except Exception as e:
        network._log("lobby broadcast error: {}".format(e))


def _notify(text):
    network._notify(text)


def _notify_worker(text):
    """v9.30 H-10: 工作线程/网络线程安全通知，优先走主线程队列 notify_async。"""
    fn = getattr(network, "notify_async", None)
    if fn is not None:
        fn(text)
    else:
        _notify(text)


# ============ 主机侧事件 ============
def on_client_connected(player_id, addr):
    """新客户端 TCP 连接（握手完成，等 hello）"""
    network._log("lobby: client {} connected, waiting hello".format(player_id))


def on_client_disconnect(player_id, reserve_seat=True):
    """客户端断开 → 移除成员 + 保留席位(120s) + 级联清理（v9.26 + v9.30 M-8 + v9.40 席位保留）。"""
    global _members, _travel_acks, _recv_save_cache, _room_generation
    removed_member = None
    with _members_lock:  # v9.26: 检查-修改原子化
        if player_id in _members:
            removed_member = dict(_members[player_id])
            name = removed_member.get("name", "?")
            del _members[player_id]
            _room_generation += 1
            if reserve_seat and player_id != 0 and name:
                exp = time.time() + SEAT_RESERVE_SECONDS
                removed_member["seat_expire_ts"] = exp
                removed_member["online"] = False
                _reserved_seats[(ROOM_CODE, name)] = {
                    "player_id": player_id,
                    "name": name,
                    "expire_ts": exp,
                    "member_snapshot": removed_member,
                }
            network._log("lobby: {} left/disconnected (reserve={})".format(name, reserve_seat))
            _notify_worker("{} 离开了房间".format(name))
    if removed_member is not None:
        _broadcast_state()
    _save_sync_acks.discard(player_id)  # v9.30 M-8: 随成员变动清理 ack 集
    # v9.26: 级联清理（Gemini 架构审查 #4——离线级联结算）
    if player_id in _travel_acks:
        _travel_acks.discard(player_id)
        network._log("lobby: travel_acks cleaned for {}".format(player_id))
        try:
            if _travel_acks.issuperset({
                pid for pid, m in _members.items()
                if m.get("online", True) and int(m.get("role", ROLE_MEMBER)) != ROLE_SPECTATOR
            }):
                _travel_force_start()
        except Exception:
            pass
    _recv_save_cache.clear()


def add_host_self(visibility="public", password="", room_code=None):
    """房主把自己加入房间列表 + 生成房间码 + 设置可见性（含 v9.40 持久化恢复）。"""
    global _members, ROOM_CODE, ROOM_VISIBILITY, ROOM_PASSWORD, MAX_PLAYERS
    global _room_generation, _require_mods_match, _room_settings
    persisted = load_room_settings() if room_code else None
    if room_code and persisted is not None and persisted.room_code == room_code:
        ROOM_CODE = room_code
        ROOM_VISIBILITY = visibility if visibility in ("public", "private") else persisted.visibility
        MAX_PLAYERS = persisted.max_players
        _require_mods_match = persisted.require_mods_match
    else:
        ROOM_CODE = room_code or _gen_room_code()
        ROOM_VISIBILITY = visibility if visibility in ("public", "private") else "public"
    ROOM_PASSWORD = password if ROOM_VISIBILITY == "private" else ""
    _room_settings = RoomSettings(
        room_code=ROOM_CODE,
        visibility=ROOM_VISIBILITY,
        max_players=MAX_PLAYERS,
        require_mods_match=_require_mods_match,
        seat_reserve_seconds=SEAT_RESERVE_SECONDS,
        created_ts=time.time(),
    )
    with _members_lock:
        _members[0] = {
            "player_id": 0,
            "name": _get_player_name(),
            "ip": "127.0.0.1",
            "role": ROLE_HOST,
            "ready": False,
            "in_lot": False,
            "is_host": True,
            "online": True,
            "last_seen": time.time(),
            "mods_ok": True,
        }
        _room_generation += 1
    save_room_settings()
    _write_state_file()
    try:
        from multimod import mod_sync
        mod_sync.refresh_host_manifest_async(room_code=ROOM_CODE)
    except Exception:
        pass
    network._log("lobby: host {} created room, code={}, visibility={}".format(
        _members[0]["name"], ROOM_CODE, ROOM_VISIBILITY))


def on_hello(player_id, name, ip, role=ROLE_MEMBER, room_code=""):
    """客户端发来 hello → 加入成员列表 + 席位恢复 + 幂等处理 + 广播。

    返回 (bool accepted, bool seat_restored)
    """
    global _members, _room_generation
    _expire_reserved_seats()
    # v9.30 M-9: 从真实 socket 对端取 IP（不信客户端自报）
    real_ip = ip or ""
    try:
        if hasattr(network, "_clients") and player_id in network._clients:
            _addr = network._clients[player_id][1]
            if isinstance(_addr, (tuple, list)) and _addr:
                real_ip = str(_addr[0])
    except Exception:
        pass
    clean_name = (name or "").strip()[:16]
    clean_name = "".join(c for c in clean_name if c.isprintable() and ord(c) >= 32)
    final_name = clean_name or "玩家{}".format(player_id)
    try:
        parsed_role = int(role)
    except (TypeError, ValueError):
        parsed_role = ROLE_MEMBER
    if parsed_role not in (ROLE_HOST, ROLE_SUBHOST, ROLE_MEMBER, ROLE_SPECTATOR):
        parsed_role = ROLE_MEMBER
    if parsed_role == ROLE_HOST and player_id != 0:
        parsed_role = ROLE_MEMBER

    seat_restored = False
    with _members_lock:
        # v9.25: 房间人数上限（新成员检查；重连幂等更新放行）
        if player_id not in _members and len(_members) >= MAX_PLAYERS:
            network._log("lobby: room full, rejected {}".format(player_id))
            entry = network._clients.get(player_id) if hasattr(network, "_clients") else None
            if entry is not None:
                network._send_json(entry[0], {"type": "join_rejected", "reason": "room_full"})
            elif network._client_socket is not None:
                network._send_json(network._client_socket, {"type": "join_rejected", "reason": "room_full"})
            return False, False

        existing = _members.get(player_id)
        if existing is not None:
            # v9.30 M-9: 重复/重连 hello 幂等——保留 ready/in_lot/role/mods_ok
            existing["name"] = final_name
            existing["ip"] = real_ip or existing.get("ip", "")
            existing["online"] = True
            existing["last_seen"] = time.time()
            joined_name = existing["name"]
        else:
            # v9.40: 检查是否有未过期的席位保留（同房间 + 同玩家名）
            seat_key = (room_code or ROOM_CODE, final_name)
            reserved = _reserved_seats.pop(seat_key, None)
            if reserved and reserved.get("expire_ts", 0) > time.time():
                snap = dict(reserved.get("member_snapshot") or {})
                snap["player_id"] = player_id
                snap["name"] = final_name
                snap["ip"] = real_ip
                snap["is_host"] = False
                snap["online"] = True
                snap["last_seen"] = time.time()
                snap["seat_expire_ts"] = 0.0
                if parsed_role == ROLE_SPECTATOR:
                    snap["role"] = ROLE_SPECTATOR
                _members[player_id] = snap
                seat_restored = True
                joined_name = final_name
            else:
                _members[player_id] = {
                    "player_id": player_id,
                    "name": final_name,
                    "ip": real_ip,
                    "role": parsed_role,
                    "ready": False,
                    "in_lot": False,
                    "is_host": False,
                    "online": True,
                    "last_seen": time.time(),
                    "mods_ok": None,
                }
                joined_name = _members[player_id]["name"]
        _room_generation += 1
    network._log("lobby: {} {} room (pid={}, role={})".format(
        joined_name, "rejoined(seat)" if seat_restored else "joined", player_id,
        _members[player_id].get("role", ROLE_MEMBER)))
    _notify_worker("{} {}了房间".format(joined_name, "重连回到" if seat_restored else "加入"))
    _broadcast_state()
    return True, seat_restored


# ============ M3d 增强: 心跳检测 ============
def on_heartbeat(player_id):
    """收到客户端心跳 → 更新 last_seen + 恢复 online"""
    changed = False
    name = ""
    with _members_lock:
        if player_id in _members:
            _members[player_id]["last_seen"] = time.time()
            if not _members[player_id].get("online"):
                _members[player_id]["online"] = True
                name = _members[player_id].get("name", str(player_id))
                changed = True
    if changed:
        network._log("lobby: {} back online".format(name))
        _broadcast_state()


def check_heartbeats():
    """主机每 5s 检查成员心跳超时 → 标记离线 + 写 120s 席位保留（v9.30 H-5 / v9.40）。"""
    global _members
    if not network._is_host:
        return
    now = time.time()
    changed = False
    timed_out = []
    with _members_lock:
        for pid, m in list(_members.items()):
            # v9.30 H-5: 按 pid 跳过本机/0 号房主位，防止 promote_member 后误标房主离线
            if pid == 0 or pid == network._my_player_id:
                continue
            if now - m.get("last_seen", now) > HEARTBEAT_TIMEOUT:
                if m.get("online"):
                    m["online"] = False
                    exp = now + SEAT_RESERVE_SECONDS
                    m["seat_expire_ts"] = exp
                    _reserved_seats[(ROOM_CODE, m.get("name", ""))] = {
                        "player_id": pid,
                        "name": m.get("name", ""),
                        "expire_ts": exp,
                        "member_snapshot": dict(m),
                    }
                    timed_out.append((pid, m.get("name", str(pid)), exp))
                    changed = True
    for pid, name, exp in timed_out:
        network._log("lobby: {} offline (heartbeat timeout, seat reserved 120s)".format(name))
        _notify_worker("{} 掉线了（席位保留 {}s）".format(name, SEAT_RESERVE_SECONDS))
        try:
            with network._clients_lock:
                entry = network._clients.get(pid)
                sock = entry[0] if entry else None
            if sock is not None:
                network._send_json(sock, {
                    "type": "seat_reserved",
                    "player_id": pid,
                    "ttl": SEAT_RESERVE_SECONDS,
                    "expire_ts": exp,
                })
        except Exception:
            pass
    if changed:
        _broadcast_state()


def start_heartbeat():
    """客户端开始心跳（v9.30 M-1: 单实例运行守卫，防止欢迎包重起多个永驻线程）。"""
    global _last_heartbeat_ts, _heartbeat_running
    if network._is_host or _heartbeat_running:
        return
    _heartbeat_running = True

    def _beat():
        global _last_heartbeat_ts, _heartbeat_running
        try:
            while _heartbeat_running:
                try:
                    if network._client_socket is not None:
                        network._send_json(network._client_socket, {"type": "heartbeat"})
                    _last_heartbeat_ts = time.time()
                except Exception:
                    pass
                time.sleep(HEARTBEAT_INTERVAL)
        finally:
            _heartbeat_running = False

    threading.Thread(target=_beat, daemon=True).start()
    network._log("lobby: heartbeat started")


# ============ M3d 增强: 存档自动传输（SimSync 模式） ============
# 房主选择存档文件 → base64 分块发送 → 成员自动写入 Saves 目录
# v7.0: 块大小 64KB（研究: Python TCP 64KB 高效分块）→ base64 后 ~89KB/包
SAVES_DIR = os.path.join(os.path.expanduser("~"), "Documents", "Electronic Arts",
                         "The Sims 4", "Saves")
SAVE_CHUNK_SIZE = 64 * 1024  # 64KB 每块（研究推荐值）


def _pick_latest_save():
    """v9.20.1: 选 Saves 目录最新 .save 文件（排除 .bak/备份）"""
    try:
        os.makedirs(SAVES_DIR, exist_ok=True)
        saves = [f for f in os.listdir(SAVES_DIR)
                 if f.endswith(".save") and not f.endswith(".bak")]
        if not saves:
            network._log("lobby: no save files in {}".format(SAVES_DIR))
            return None
        saves.sort(key=lambda f: os.path.getmtime(os.path.join(SAVES_DIR, f)), reverse=True)
        return saves[0]
    except Exception as e:
        network._log("lobby pick save error: {}".format(e))
        return None


_SAFE_SAVE_RE = re.compile(r"^[A-Za-z0-9_.\-]+\.save(?:\.bak)?$")
_RAW_STREAM_CHUNK = 48 * 1024  # 3 字节整数倍，base64 后约 64KB（SAVE_CHUNK_SIZE）


def _safe_save_filename(filename):
    """v9.25 + v9.30 S-6/S-7: 存档文件名安全校验（防路径穿越——../../ 任意文件写入 RCE）。"""
    if not isinstance(filename, str) or not filename:
        return None
    if "/" in filename or "\\" in filename or ".." in filename:
        network._log("lobby: invalid save filename rejected (sep/traversal): {!r}".format(filename))
        return None
    name = os.path.basename(filename)
    if name != filename or not _SAFE_SAVE_RE.match(name):
        network._log("lobby: invalid save filename rejected: {!r}".format(filename))
        return None
    return name


def host_send_save_file(filename):
    """房主发送存档文件给所有客户端（v9.30 M-5: 流式分块读盘，不把整档读入内存）。"""
    try:
        import base64
        safe = _safe_save_filename(filename)
        if safe is None:
            return False, "非法存档文件名"
        path = os.path.join(SAVES_DIR, safe)
        if not os.path.exists(path):
            return False, "存档不存在: {}".format(path)
        total_bytes = os.path.getsize(path)
        total_chunks = max(1, (total_bytes + _RAW_STREAM_CHUNK - 1) // _RAW_STREAM_CHUNK)
        sha_h = hashlib.sha256()
        with open(path, "rb") as f:
            while True:
                buf = f.read(_RAW_STREAM_CHUNK)
                if not buf:
                    break
                sha_h.update(buf)
        file_sha = sha_h.hexdigest()
        network._log("lobby: sending save {} ({}B, {} chunks, sha={})".format(
            safe, total_bytes, total_chunks, file_sha[:12]))
        _notify_worker("正在发送存档 {} ({:.1f}KB)...".format(safe, total_bytes / 1024))
        with open(path, "rb") as f:
            if total_bytes == 0:
                network._broadcast({
                    "type": "save_chunk",
                    "filename": safe,
                    "index": 0,
                    "total": 1,
                    "total_bytes": 0,
                    "data": "",
                    "sha256": file_sha,
                })
            else:
                for i in range(total_chunks):
                    raw_part = f.read(_RAW_STREAM_CHUNK)
                    if not raw_part:
                        break
                    b64_part = base64.b64encode(raw_part).decode("ascii")
                    network._broadcast({
                        "type": "save_chunk",
                        "filename": safe,
                        "index": i,
                        "total": total_chunks,
                        "total_bytes": total_bytes,
                        "data": b64_part,
                        "sha256": file_sha,
                    })
        network._broadcast({
            "type": "save_chunk_done",
            "filename": safe,
            "total_bytes": total_bytes,
            "sha256": file_sha,
        })
        _notify_worker("存档发送完成!")
        network._log("lobby: save send complete {}".format(safe))
        return True, "已发送 {}".format(safe)
    except Exception as e:
        network._log("lobby send save error: {}".format(e))
        return False, str(e)


# 客户端接收缓存: filename -> {chunks: {}, total, total_bytes, sha256, retries, completed}
_recv_save_cache = {}
_MAX_RECV_SAVE_FILES = 4


def _resend_save_chunks(filename, missing_indices):
    """v9.5 + v9.30 H-1: 房主重发缺失存档块 + 补发 save_chunk_done（含 sha256）。"""
    try:
        import base64
        safe = _safe_save_filename(filename)
        if safe is None:
            return
        path = os.path.join(SAVES_DIR, safe)
        if not os.path.exists(path):
            network._log("lobby: resend failed, save missing {}".format(path))
            return
        with open(path, "rb") as f:
            raw = f.read()
        file_sha = hashlib.sha256(raw).hexdigest()
        total_chunks = max(1, (len(raw) + _RAW_STREAM_CHUNK - 1) // _RAW_STREAM_CHUNK)
        sent = 0
        for i in missing_indices:
            try:
                idx = int(i)
            except (TypeError, ValueError):
                continue
            if 0 <= idx < total_chunks:
                raw_part = raw[idx * _RAW_STREAM_CHUNK:(idx + 1) * _RAW_STREAM_CHUNK]
                chunk = base64.b64encode(raw_part).decode("ascii")
                network._broadcast({
                    "type": "save_chunk", "filename": safe,
                    "index": idx, "total": total_chunks,
                    "total_bytes": len(raw), "data": chunk,
                    "sha256": file_sha,
                })
                sent += 1
        network._broadcast({
            "type": "save_chunk_done",
            "filename": safe,
            "total_bytes": len(raw),
            "sha256": file_sha,
        })
        network._log("lobby: resent {} missing chunks + done of {}".format(sent, safe))
    except Exception as e:
        network._log("lobby resend error: {}".format(e))


def _finalize_received_save(filename, expect_sha=""):
    """v9.30 H-1/S-7/M-13: 拼装已收齐的存档块，校验 SHA256 与目录限制，轮转 3 份备份并写盘。"""
    global _recv_save_cache
    import base64
    cache = _recv_save_cache.get(filename)
    if not cache or cache.get("completed"):
        return False
    total = int(cache.get("total", 0) or 0)
    chunks = cache.get("chunks", {})
    if total <= 0 or len(chunks) < total or sorted(chunks.keys()) != list(range(total)):
        return False
    sha_expected = expect_sha or cache.get("sha256", "")
    # 兼容按块 base64 拼接（测试 v94/v95/v98）或逐块 decode 拼接（非 3 的倍数按完整字符串拼再 decode，逐块独立 decode 更健壮）
    try:
        parts = [base64.b64decode(chunks[i]) for i in range(total)]
        # 若每块各自编码导致拼后无填充问题直接用 parts；仅在 legacy 整串切 b64 时回退整体 decode
        raw = b"".join(parts)
    except Exception:
        b64_all = "".join(chunks[i] for i in range(total))
        raw = base64.b64decode(b64_all)
    actual = hashlib.sha256(raw).hexdigest() if sha_expected else ""
    if sha_expected and actual != sha_expected:
        # 兼容旧测试把整串 base64 按 SAVE_CHUNK_SIZE 切割（切片可能非 4 的倍数）
        try:
            raw2 = base64.b64decode("".join(chunks[i] for i in range(total)))
            actual2 = hashlib.sha256(raw2).hexdigest()
            if actual2 == sha_expected:
                raw = raw2
                actual = actual2
        except Exception:
            pass
    if sha_expected and actual != sha_expected:
        network._log("lobby: save SHA mismatch! {} != {}".format(
            actual[:12], sha_expected[:12]))
        _notify_worker("存档校验失败（可能损坏），请房主重新发送")
        _recv_save_cache.pop(filename, None)
        if network._client_socket is not None:
            network._send_json(network._client_socket, {
                "type": "save_sync_ack", "ok": False, "filename": filename,
                "reason": "sha256_mismatch",
            })
        return False

    os.makedirs(SAVES_DIR, exist_ok=True)
    dest = os.path.join(SAVES_DIR, filename)
    saves_real = os.path.realpath(SAVES_DIR)
    dest_real = os.path.realpath(dest)
    if not dest_real.startswith(saves_real + os.sep):
        network._log("lobby: save dest escapes SAVES_DIR rejected: {}".format(dest_real))
        _recv_save_cache.pop(filename, None)
        return False

    # v9.30 M-13: 轮转时间戳 .bak，保留最近 3 份
    if os.path.exists(dest):
        bak_path = "{}.{}.bak".format(dest, time.strftime("%Y%m%d%H%M%S"))
        try:
            if os.path.exists(bak_path):
                bak_path = "{}.{}_{}.bak".format(dest, time.strftime("%Y%m%d%H%M%S"), int(time.time() * 1000) % 1000)
            os.replace(dest, bak_path)
            baks = sorted(
                f for f in os.listdir(SAVES_DIR)
                if f.startswith(filename + ".") and f.endswith(".bak")
            )
            for old_bak in baks[:-3]:
                try:
                    os.remove(os.path.join(SAVES_DIR, old_bak))
                except Exception:
                    pass
        except Exception:
            try:
                os.replace(dest, dest + ".bak")
            except Exception:
                pass

    tmp_dest = dest + ".tmp"
    with open(tmp_dest, "wb") as f:
        f.write(raw)
    os.replace(tmp_dest, dest)
    cache["completed"] = True
    _recv_save_cache.pop(filename, None)
    _notify_worker("存档已接收并写入: {} ({:.1f}KB, 校验✅)".format(filename, len(raw) / 1024))
    network._log("lobby: save received and written {} ({}B, sha={})".format(
        filename, len(raw), actual[:12] if sha_expected else "n/a"))
    _notify_worker("存档已同步! 请返回主菜单后重新加载存档 {}".format(filename))
    if network._client_socket is not None:
        network._send_json(network._client_socket, {
            "type": "save_sync_ack", "ok": True, "filename": filename,
        })
    return True


def on_save_chunk(data):
    """客户端收到存档块 → 缓存（v9.28 校验 + v9.30 H-1 补齐自动组装 + M-6 上限）。"""
    global _recv_save_cache
    filename = _safe_save_filename(data.get("filename", ""))
    if filename is None:
        return
    index = data.get("index", 0)
    total = data.get("total", 1)
    chunk = data.get("data", "")
    try:
        index = int(index)
        total = int(total)
    except (TypeError, ValueError):
        return
    if total <= 0 or total > 20000 or index < 0 or index >= total:
        network._log("lobby: save chunk rejected idx={} total={}".format(index, total))
        return
    if not isinstance(chunk, str) or len(chunk) > SAVE_CHUNK_SIZE * 3 // 2:
        network._log("lobby: save chunk oversized ({}B), rejected".format(len(chunk) if isinstance(chunk, str) else -1))
        return
    # v9.30 M-6: 限制缓存文件数 ≤ 4
    while len(_recv_save_cache) >= _MAX_RECV_SAVE_FILES and filename not in _recv_save_cache:
        oldest = next(iter(_recv_save_cache))
        _recv_save_cache.pop(oldest, None)
    if filename not in _recv_save_cache:
        _recv_save_cache[filename] = {
            "chunks": {}, "total": total, "sha256": str(data.get("sha256", "")),
            "retries": 0, "done_seen": False, "completed": False,
        }
    cache = _recv_save_cache[filename]
    cache["chunks"][index] = chunk
    cache["total"] = total
    if data.get("sha256"):
        cache["sha256"] = str(data.get("sha256"))
    got = len(cache["chunks"])
    if total > 0 and got % max(1, total // 4) == 0:
        network._log("lobby: save recv {}/{} chunks".format(got, total))
    # H-1: 若 done 信号已到（重传补块场景）且全部块已齐 → 立即组装写盘
    if cache.get("done_seen") and got >= total and sorted(cache["chunks"].keys()) == list(range(total)):
        _finalize_received_save(filename, cache.get("sha256", ""))


def on_save_chunk_done(data):
    """客户端收完所有块 → 拼装 + SHA256 校验 + 写入 Saves（v9.30 H-1 修复）。"""
    global _recv_save_cache
    try:
        filename = _safe_save_filename(data.get("filename", ""))
        if filename is None or filename not in _recv_save_cache:
            return
        cache = _recv_save_cache[filename]
        cache["done_seen"] = True
        if data.get("sha256"):
            cache["sha256"] = str(data.get("sha256"))
        total = cache["total"]
        chunks = cache["chunks"]
        if len(chunks) < total:
            missing = [i for i in range(total) if i not in chunks]
            network._log("lobby: save recv missing chunks {} ({}/{})".format(
                missing[:5], len(chunks), total))
            retries = cache.get("retries", 0)
            cache["retries"] = retries + 1
            if retries < 3:
                _notify_worker("存档块缺失，正在请求重传 ({} 块)...".format(len(missing)))
                if network._client_socket is not None:
                    network._send_json(network._client_socket, {
                        "type": "save_resend_req", "filename": filename,
                        "missing": missing, "total": total,
                    })
                return
            _notify_worker("存档接收仍不完整，请房主重新发送")
            _recv_save_cache.pop(filename, None)
            return
        if sorted(chunks.keys()) != list(range(total)):
            network._log("lobby: save recv chunk gap! {} != 0..{}".format(
                sorted(chunks.keys()), total - 1))
            _notify_worker("存档块缺失，请房主重新发送")
            return
        _finalize_received_save(filename, data.get("sha256", ""))
    except Exception as e:
        network._log("lobby save write error: {}".format(e))
        _notify_worker("存档写入失败: {}".format(e))


# ============ M3d 增强: 主机迁移（Unity EOS 5s 机制，简化文件协调版） ============
# 房主掉线 → 所有客户端检测到断开 → 写 claim 文件（player_id + 时间戳）
# → 3s 后读文件：player_id 最小者成为新房主 → 开始监听 → 其他客户端重连
MIGRATION_CLAIM_PATH = os.path.join(os.path.expanduser("~"), "Documents", "Electronic Arts",
                                    "The Sims 4", "Mods", "mp_migration_claim.json")
MIGRATION_SETTLE_SEC = 3.0   # 竞选等待时间（Unity 建议 5s，我们简化 3s）
_last_known_host_ip = ""


def set_host_ip(ip):
    """记录主机 IP（客户端用于迁移重连）"""
    global _last_known_host_ip
    _last_known_host_ip = ip or ""


def schedule_reconnect_with_backoff(broken_sock=None):
    """v7.0 + v9.30 S-2/M-3/M-4: 断线自动重连（原子锁 + client_nonce + 密码 + finally 关 sock）"""
    global _last_known_host_ip, _reconnect_in_progress
    if not _reconnect_lock.acquire(blocking=False):
        network._log("reconnect: loop already running, skip")
        return
    _reconnect_in_progress = True
    try:
        from multimod import network as net

        def _reconnect_loop():
            global _reconnect_in_progress
            try:
                delay = 1.5
                attempts = 0
                while attempts < 20:
                    time.sleep(delay)
                    if (broken_sock is not None
                            and net._client_socket is not None
                            and net._client_socket is not broken_sock):
                        network._log("reconnect: socket replaced, skipping")
                        return
                    if net._client_socket is not None:
                        if net._network_thread and net._network_thread.is_alive():
                            network._log("reconnect: already connected, skipping")
                            return
                        network._log("reconnect: stale socket, resetting")
                        try:
                            net._client_socket.close()
                        except Exception:
                            pass
                        net._client_socket = None
                    host_ip = _last_known_host_ip or claim_get_host_ip()
                    if not host_ip or host_ip == "127.0.0.1":
                        network._log("reconnect: no host ip")
                        return
                    attempts += 1
                    sock = None
                    connected_ok = False
                    try:
                        network._log("reconnect attempt {}/{} to {}:{} (delay {:.1f}s)".format(
                            attempts, 20, host_ip, net.DEFAULT_PORT, delay))
                        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                        sock.settimeout(3)
                        sock.connect((host_ip, net.DEFAULT_PORT))
                        sock.settimeout(None)
                        net._client_socket = sock
                        connected_ok = True
                        network._log("reconnect: connected to {}:{}".format(host_ip, net.DEFAULT_PORT))
                        _notify_worker("已重连主机")
                        # v9.30 S-2: 重连握手带 client_nonce + 真实密码（同首次 _client_thread）
                        try:
                            net._my_nonce = net._gen_nonce()
                            _pw = getattr(net, "_pending_hello_password", "") or ""
                            _role = ROLE_MEMBER
                            try:
                                _cfg = net._load_launcher_config() or {}
                                if not _pw:
                                    _pw = _cfg.get("password", "")
                                if _cfg.get("spectator"):
                                    _role = ROLE_SPECTATOR
                            except Exception:
                                pass
                            net._pending_hello_password = _pw
                            hello_msg = {
                                "type": "hello",
                                "name": _get_player_name(),
                                "password": _pw,
                                "proto_version": net.PROTO_VERSION,
                                "client_nonce": net._my_nonce.decode("utf-8"),
                                "role": _role,
                            }
                            if ROOM_CODE:
                                hello_msg["room_code"] = ROOM_CODE
                            net._send_json(sock, hello_msg, prio=0)
                        except Exception:
                            pass
                        net._ensure_alarm()
                        threading.Thread(target=net._recv_loop, args=(sock, True), daemon=True).start()
                        return
                    except Exception as e:
                        network._log("reconnect attempt failed: {}".format(e))
                    finally:
                        # v9.30 M-4: connect 失败时关闭 socket 防 FD 泄漏
                        if not connected_ok and sock is not None:
                            try:
                                sock.close()
                            except Exception:
                                pass
                    delay = min(delay * 2, 60.0) * random.uniform(0.8, 1.2)
                network._log("reconnect exhausted, triggering host migration")
                on_host_disconnect()
            finally:
                _reconnect_in_progress = False
                try:
                    _reconnect_lock.release()
                except RuntimeError:
                    pass

        threading.Thread(target=_reconnect_loop, daemon=True).start()
    except Exception as e:
        _reconnect_in_progress = False
        try:
            _reconnect_lock.release()
        except RuntimeError:
            pass
        network._log("reconnect schedule error: {}".format(e))


def on_host_disconnect():
    """客户端检测到房主断开 → 触发迁移竞选（v9.30 S-4 / v9.40 M-2 带 addrs + generation）"""
    global _members
    try:
        members_snap = _members_snapshot()
        candidates = [m for m in members_snap
                      if not m.get("is_host") and m.get("online", True)]
        my_pid = network._my_player_id
        if not candidates:
            return
        local_addrs = [a for a in (_collect_local_addrs() or "").split(";") if a]
        cand_addrs = {}
        try:
            if os.path.exists(MIGRATION_CLAIM_PATH):
                with open(MIGRATION_CLAIM_PATH, "r", encoding="utf-8") as rf:
                    prev = json.load(rf)
                if isinstance(prev.get("candidate_addrs"), dict):
                    cand_addrs = dict(prev["candidate_addrs"])
        except Exception:
            pass
        if local_addrs:
            cand_addrs[str(my_pid)] = local_addrs
        claim = {
            "my_player_id": my_pid,
            "my_name": _get_player_name(),
            "ts": time.time(),
            "generation": _room_generation,
            "candidates": [c["player_id"] for c in candidates],
            "candidate_names": {c["player_id"]: c["name"] for c in candidates},
            "candidate_addrs": cand_addrs,
            "addrs": local_addrs,
            "host_ip": _last_known_host_ip,
            "room_code": ROOM_CODE,
            "visibility": ROOM_VISIBILITY,
            "password": ROOM_PASSWORD,
        }
        os.makedirs(os.path.dirname(MIGRATION_CLAIM_PATH), exist_ok=True)
        with open(MIGRATION_CLAIM_PATH, "w", encoding="utf-8") as f:
            json.dump(claim, f, ensure_ascii=False)
        network._log("lobby: host disconnect, migration claim written (my_pid={})".format(my_pid))
        _notify_worker("房主掉线，正在竞选新房主...")

        def _settle():
            time.sleep(MIGRATION_SETTLE_SEC)
            try:
                _complete_migration()
            except Exception as e:
                network._log("migration settle error: {}".format(e))

        threading.Thread(target=_settle, daemon=True).start()
    except Exception as e:
        network._log("migration claim error: {}".format(e))


def _complete_migration():
    """竞选结算：player_id 最小者成为新房主（v9.30 S-4 传递赢家地址）"""
    global _members
    try:
        if not os.path.exists(MIGRATION_CLAIM_PATH):
            return
        with open(MIGRATION_CLAIM_PATH, "r", encoding="utf-8") as f:
            claim = json.load(f)
        my_pid = network._my_player_id
        candidates = claim.get("candidates", [])
        if my_pid not in candidates:
            return
        new_host_pid = min(candidates)
        if my_pid == new_host_pid:
            _become_new_host(claim)
        else:
            cand_addrs = claim.get("candidate_addrs") or {}
            winner_list = cand_addrs.get(str(new_host_pid)) or cand_addrs.get(new_host_pid) or claim.get("addrs") or []
            winner_ip = winner_list[0] if winner_list else ""
            network._log("lobby: {} is new host (ip={}), waiting for re-connect".format(new_host_pid, winner_ip))
            _notify_worker("{} 成为新房主，正在重连...".format(
                claim.get("candidate_names", {}).get(str(new_host_pid),
                claim.get("candidate_names", {}).get(new_host_pid, "成员"))))
            _schedule_reconnect(target_ip=winner_ip, room_code=claim.get("room_code", ROOM_CODE))
    except Exception as e:
        network._log("migration complete error: {}".format(e))


def _become_new_host(claim):
    """成为新房主：清理旧客机网络残留（v9.30 S-3）+ 开服务器 + 广播"""
    global _members, ROOM_CODE, ROOM_VISIBILITY, ROOM_PASSWORD, _room_generation
    try:
        from multimod import network as net
        # v9.30 S-3: 清理旧客机时代的连接/密钥/nonce/socket 残留
        with net._clients_lock:
            net._clients.clear()
            net._sock_pid_index.clear()
            net._hmac_keys.clear()
            net._conn_nonces.clear()
            net._released_pids = []
            old_cli = net._client_socket
            net._client_socket = None
        if old_cli is not None:
            try:
                old_cli.close()
            except Exception:
                pass
        net._next_player_id = 1
        net._is_host = True
        net._my_player_id = 0

        ROOM_CODE = claim.get("room_code") or _gen_room_code()
        ROOM_VISIBILITY = claim.get("visibility", "public")
        ROOM_PASSWORD = claim.get("password", "")
        with _members_lock:
            _members = {
                0: {
                    "player_id": 0,
                    "name": _get_player_name(),
                    "ip": "127.0.0.1",
                    "role": ROLE_HOST,
                    "ready": False,
                    "in_lot": False,
                    "is_host": True,
                    "online": True,
                    "last_seen": time.time(),
                    "mods_ok": True,
                }
            }
            _room_generation += 1
        try:
            from multimod import clock_sync
            clock_sync.set_host_flag(True)
        except Exception:
            pass
        net._network_thread = threading.Thread(target=net._server_thread, daemon=True)
        net._network_thread.start()
        try:
            net._start_host_discovery()
        except Exception:
            pass
        _write_state_file()
        network._log("lobby: I am new host now, room recreated")
        _notify_worker("🏠 你已成为新房主！其他成员将自动重连")
        try:
            os.remove(MIGRATION_CLAIM_PATH)
        except Exception:
            pass
    except Exception as e:
        network._log("become new host error: {}".format(e))


def _schedule_reconnect(target_ip="", room_code=""):
    """非新房主：延迟重连到新房主（v9.30 S-4: 优先赢家 IP，回退 UDP room_code 发现）"""
    try:
        from multimod import network as net

        def _reconnect():
            time.sleep(MIGRATION_SETTLE_SEC + 2)
            try:
                host_ip = target_ip
                if not host_ip or host_ip == "127.0.0.1":
                    # 尝试从 UDP 局域网发现中按 room_code 寻找新房主
                    try:
                        rooms = net.get_discovered_rooms()
                        for rip, rinfo in rooms.items():
                            if room_code and rinfo.get("room_code") == room_code:
                                host_ip = rip
                                break
                    except Exception:
                        pass
                if not host_ip:
                    host_ip = _last_known_host_ip or claim_get_host_ip()
                if not host_ip or host_ip == "127.0.0.1":
                    network._log("migration: no host ip to reconnect")
                    return
                set_host_ip(host_ip)
                network._log("migration: reconnecting to {}:{}".format(host_ip, net.DEFAULT_PORT))
                net._client_socket = None
                net._network_thread = threading.Thread(
                    target=net._client_thread, args=(host_ip,), daemon=True)
                net._network_thread.start()
            except Exception as e:
                network._log("reconnect error: {}".format(e))

        threading.Thread(target=_reconnect, daemon=True).start()
    except Exception as e:
        network._log("schedule reconnect error: {}".format(e))


def claim_get_host_ip():
    """从竞选文件读原主机 IP"""
    try:
        if os.path.exists(MIGRATION_CLAIM_PATH):
            with open(MIGRATION_CLAIM_PATH, "r", encoding="utf-8") as f:
                return json.load(f).get("host_ip", "")
    except Exception:
        pass
    return ""


def leave_room():
    """本机离开房间（v9.30 M-10: 彻底清理 socket/心跳/缓存）"""
    global _members, _save_sync_phase, _start_granted, _heartbeat_running
    try:
        _heartbeat_running = False
        if not network._is_host and network._client_socket is not None:
            network._send_json(network._client_socket, {"type": "leave"})
            try:
                network._client_socket.close()
            except Exception:
                pass
            network._client_socket = None
        with _members_lock:
            _members = {}
        _save_sync_phase = "idle"
        _start_granted = False
        _recv_save_cache.clear()
        _write_state_file()
        network._log("lobby: left room")
    except Exception as e:
        network._log("lobby leave error: {}".format(e))


def on_leave(player_id):
    """成员主动离开 → 移除（不保留席位）+ 广播"""
    global _members, _room_generation
    name = None
    with _members_lock:
        if player_id in _members:
            name = _members[player_id]["name"]
            del _members[player_id]
            _room_generation += 1
    if name is not None:
        _reserved_seats.pop((ROOM_CODE, name), None)
        _save_sync_acks.discard(player_id)
        network._log("lobby: {} left".format(name))
        _notify_worker("{} 离开了房间".format(name))
        _broadcast_state()


def kick_member(player_id, actor_pid=0):
    """踢人（v9.30 H-6 / v9.40: 支持房主和副房主，真正关 socket + 清理密钥 + 60s 冷却禁入）"""
    global _members, _room_generation
    if not network._is_host:
        return False
    if actor_pid not in (None, 0) and not can_manage_room(actor_pid):
        return False
    with _members_lock:
        if player_id == 0 or player_id not in _members:
            return False
        target = _members[player_id]
        # 副房主不能踢房主或其他副房主
        if actor_pid not in (None, 0) and int(target.get("role", ROLE_MEMBER)) <= ROLE_SUBHOST:
            return False
        name = target.get("name", str(player_id))
        ip = target.get("ip", "")
        del _members[player_id]
        _room_generation += 1
    _reserved_seats.pop((ROOM_CODE, name), None)
    _save_sync_acks.discard(player_id)
    now = time.time()
    if ip:
        _kicked_bans[("ip", ip)] = now + 60.0
    if name:
        _kicked_bans[("name", name)] = now + 60.0

    # H-6: 通知并真正断开被踢者 socket + 清理全套网络状态
    sock = None
    with network._clients_lock:
        entry = network._clients.get(player_id)
        if entry is not None:
            sock = entry[0]
    if sock is not None:
        try:
            network._send_json(sock, {"type": "kicked", "reason": "房主将你移出房间"})
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass
        with network._clients_lock:
            network._clients.pop(player_id, None)
            network._sock_pid_index.pop(id(sock), None)
            network._hmac_keys.pop(player_id, None)
            network._conn_nonces.pop(player_id, None)
        network._release_pid(player_id)
    network._log("lobby: {} kicked".format(name))
    _notify_worker("已将 {} 移出房间".format(name))
    _broadcast_state()
    return True


def grant_role(player_id, role):
    """v9.40: 房主授予成员权限角色（ROLE_SUBHOST=1 / ROLE_MEMBER=2 / ROLE_SPECTATOR=3）。"""
    global _room_generation
    if not network._is_host:
        return False
    try:
        role = int(role)
    except (TypeError, ValueError):
        return False
    if role not in (ROLE_SUBHOST, ROLE_MEMBER, ROLE_SPECTATOR):
        return False
    with _members_lock:
        if player_id == 0 or player_id not in _members:
            return False
        _members[player_id]["role"] = role
        _members[player_id]["is_host"] = False
        name = _members[player_id].get("name", str(player_id))
        _room_generation += 1
    network._broadcast({"type": "perm_grant", "player_id": player_id, "role": role})
    _notify_worker("已设置 {} 权限为 {}".format(
        name, {ROLE_SUBHOST: "副房主", ROLE_MEMBER: "成员", ROLE_SPECTATOR: "观战者"}.get(role, role)))
    _broadcast_state()
    return True


def promote_member(player_id):
    """房主授予副房主或转交标记（v9.40: 赋予 ROLE_SUBHOST 真实权限并广播 perm_grant）"""
    global _members, _room_generation
    if not network._is_host:
        return False
    with _members_lock:
        if player_id == 0 or player_id not in _members:
            return False
        _members[player_id]["role"] = ROLE_SUBHOST
        _members[player_id]["is_host"] = True
        name = _members[player_id]["name"]
        _room_generation += 1
    network._broadcast({"type": "perm_grant", "player_id": player_id, "role": ROLE_SUBHOST})
    network._log("lobby: promoted {} to subhost/host".format(name))
    _notify_worker("已授予 {} 副房主管理权限".format(name))
    _broadcast_state()
    return True


def on_member_mods_status(player_id, mods_ok, diff=None):
    """v9.50: 收到客机 mod 一致性上报，更新成员 mods_ok 并在全员对齐时广播 mods_sync_done。"""
    global _room_generation
    if not network._is_host:
        return
    with _members_lock:
        if player_id not in _members:
            return
        _members[player_id]["mods_ok"] = bool(mods_ok)
        if diff is not None:
            _members[player_id]["mods_diff"] = diff
        _room_generation += 1
        active_clients = [
            m for pid, m in _members.items()
            if pid != 0 and m.get("online", True) and int(m.get("role", ROLE_MEMBER)) != ROLE_SPECTATOR
        ]
    _broadcast_state()
    if active_clients and all(m.get("mods_ok") is True for m in active_clients):
        try:
            from multimod import mod_sync
            mf_hash = mod_sync.get_host_manifest_hash()
        except Exception:
            mf_hash = ""
        network._broadcast({"type": "mods_sync_done", "manifest_hash": mf_hash})
        _notify_worker("全员 Mod 一致性校验通过 ✅")


# ============ v8.3: 旅行双端确认（研究: S4MP travel 黑屏修复） ============
# 场景切换（旅行）前双端确认：房主发起 → 成员确认 → 双端同时加载
# 避免 S4MP 经典 bug：一人先加载 → 另一人黑屏 / KeyError:2
_travel_pending = False
_travel_acks = set()


# ============ 旅行同步（v8.3 双端确认 + v9.11 场景切换增强） ============
# v9.11: 研究 S4MP 0.5.2 无限加载修复 + SimSync "travel together" 模式——
#   1) 双端确认出发（已有）
#   2) 抵达报告：客户端到新场景后广播 travel_arrived（带 zone_id）
#   3) 全员抵达确认：房主收齐后广播 travel_all_arrived → 双方确认都到了
#   4) 超时恢复：go 后 90s 未到齐 → travel_missing 提示（防黑屏/无限加载）
_travel_active = False      # 旅行进行中（场景切换锁定）
_travel_arrived = set()     # 已抵达新场景的成员（房主侧）
_travel_go_ts = 0           # go 广播时间（超时检测用）
_travel_auto_ack = True     # v9.22: 客机自动确认旅行（默认开——原实现要求每人
                            # 手输 mp_travel_ack，实际对局没人输 → 全靠 10s 超时兜底）
_travel_board = None        # v9.22: 客机侧镜像的旅行状态板（lobby 广播携带）
_travel_saved_speed = 1     # v9.23: 旅行前主机时钟速度（到齐后恢复——加载期间
                            # 客机无法处理 tick，锁时钟防时间漂移，S4MP 加载黑屏
                            # 场景的经典对策）
_follow_travel = True       # v9.24: 游戏内旅行自动跟随（主机 zone 变化 → 全员
                            # 自动切同一 zone——反编译 sims.visit_target_sim 确认
                            # sim_info.send_travel_switch_to_zone_op 为原生入口）
_travel_gen = 0             # v9.25: 旅行代次——作废旧定时器
_travel_timers = []         # v9.25: 当前旅行的分级 Timer（集中取消用）
_travel_go_members = None   # v9.30 M-11: 出发时刻参与成员快照（防途中新人卡死抵达判定）


def _cancel_travel_timers():
    """v9.25: 集中取消当前旅行的所有分级 Timer。"""
    global _travel_timers
    timers = _travel_timers
    _travel_timers = []
    for t in timers:
        try:
            t.cancel()
        except Exception:
            pass


def _start_travel_timers():
    """v9.25: 统一启动 30/60/90s 分级超时（代次捕获——旧代次触发时 no-op）。"""
    global _travel_timers
    _cancel_travel_timers()
    gen = _travel_gen
    try:
        for delay, final in ((30.0, False), (60.0, False), (90.0, True)):
            t = threading.Timer(
                delay, lambda g=gen, f=final: _travel_progress_check(f, gen=g))
            t.daemon = True
            _travel_timers.append(t)
            t.start()
    except Exception as e:
        network._log("travel timers start error: {}".format(e))


def on_host_zone_changed(new_zone_id):
    """v9.24: 主机游戏内旅行被检测到（current_zone_id 变化）→ 全员自动跟随。"""
    global _travel_active, _travel_arrived, _travel_go_ts, _travel_saved_speed, _travel_gen, _travel_go_members
    if not _follow_travel:
        network._log("lobby: follow travel off, host zone change ignored")
        return
    with _travel_lock:
        if _travel_active:
            network._log("lobby: travel already active, skip zone change")
            return
        _travel_active = True
        _travel_arrived = {0}
        _travel_go_members = {
            pid for pid, m in _members.items()
            if m.get("online", True) and int(m.get("role", ROLE_MEMBER)) != ROLE_SPECTATOR
        }
        _travel_go_ts = time.time()
        _travel_gen += 1
        try:
            from multimod import clock_sync
            sp = clock_sync.get_current_speed()
            _travel_saved_speed = int(sp) if sp is not None else 1
        except Exception:
            _travel_saved_speed = 1
        _start_travel_timers()
    try:
        _cb = getattr(network, "_send_clock_broadcast", None)
        if _cb is not None:
            _cb(0)
    except Exception as e:
        network._log("lobby: travel clock lock error: {}".format(e))
    network._broadcast({"type": "travel_follow", "zone_id": int(new_zone_id),
                        "ts": time.time()})
    _notify_worker("🧳 检测到你的旅行，成员正在自动跟随...")
    network._log("lobby: travel_follow broadcast zone={} (gen={})".format(
        new_zone_id, _travel_gen))
    _write_state_file()


def on_travel_follow(data):
    """v9.24: 客机收到主机旅行跟随 → 自动切换到同一 zone（原生 API）"""
    global _travel_active
    _travel_active = True
    zone_id = data.get("zone_id")
    network._notify("🧳 房主已出发旅行，正在自动跟随前往同一地点...")
    network._log("lobby: travel_follow received zone={}".format(zone_id))
    ok = _auto_travel_to_zone(zone_id)
    if not ok:
        network._notify("⚠️ 请手动旅行到房主的新地点（跟随失败已记录日志）")
    _write_state_file()


def _auto_travel_to_zone(zone_id):
    """v9.24: 客机自动跟随旅行——游戏原生 zone 切换。

    API 来源：反编译 server_commands/sim_commands.pyc 的 sims.visit_target_sim
    ——游戏"传送到目标小人所在地"就是一句 sim.sim_info.send_travel_switch_to_
    zone_op(zone_id=...)。同一存档同一世界模型下，客机切到同 zone 后由游戏
    自己完成加载与小人迁移。
    """
    try:
        import services
        client = services.client_manager().get_first_client()
        if client is None or client.active_sim is None:
            network._log("auto travel: no active sim")
            return False
        client.active_sim.sim_info.send_travel_switch_to_zone_op(zone_id=int(zone_id))
        network._log("lobby: auto travel switch to zone {}".format(zone_id))
        return True
    except Exception as e:
        network._log("auto travel error: {}".format(e))
        return False


def _travel_restore_clock():
    """v9.23: 旅行结束后恢复主机时钟速度（广播 saved speed，全员同步恢复）"""
    try:
        _cb = getattr(network, "_send_clock_broadcast", None)
        if _cb is not None:
            _cb(_travel_saved_speed)
            network._log("lobby: travel clock restored -> {}".format(_travel_saved_speed))
    except Exception as e:
        try:
            network._log("lobby: travel clock restore error: {}".format(e))
        except Exception:
            pass


def auto_report_arrival():
    """v9.22: 进图时自动上报抵达（network._check_lot_status 调用）。

    仅旅行锁定中生效——普通进图不上报（否则每次进图都广播 travel_arrived 刷屏）。
    原实现只有手动 mp_travel_arrived 命令，对局中没人记得输 → 到达确认形同虚设。
    """
    if not _travel_active:
        return False
    report_travel_arrived()
    return True


def toggle_travel_auto_ack():
    """v9.22: 切换客机自动确认旅行（启动器按钮 / mp_travel_auto 命令）"""
    global _travel_auto_ack
    _travel_auto_ack = not _travel_auto_ack
    _notify("旅行自动确认: {}".format("开" if _travel_auto_ack else "关"))
    _write_state_file()
    return _travel_auto_ack


def host_start_travel():
    """房主发起旅行（v9.30 H-3/H-4: _travel_lock + 追踪 10s Timer 代次，防竞态）"""
    global _travel_pending, _travel_acks, _travel_active, _travel_gen
    if not network._is_host:
        _notify("只有房主能发起旅行同步!")
        return
    with _travel_lock:
        _travel_gen += 1
        gen = _travel_gen
        _cancel_travel_timers()
        _travel_pending = True
        _travel_acks = {0}
        _travel_active = False
        try:
            t = threading.Timer(10.0, lambda g=gen: _travel_force_start(gen=g))
            t.daemon = True
            _travel_timers.append(t)
            t.start()
        except Exception:
            pass
    _notify_worker("旅行同步已发起：请所有成员在 10 秒内确认 (mp_travel_ack)")
    network._log("lobby: travel_req broadcast (gen={})".format(gen))
    network._broadcast({"type": "travel_req", "ts": time.time()})


def on_travel_ack(player_id):
    """成员确认旅行就绪"""
    global _travel_acks
    if is_spectator(player_id):
        return
    with _travel_lock:
        _travel_acks.add(player_id)
        expected = {
            pid for pid, m in _members.items()
            if m.get("online", True) and int(m.get("role", ROLE_MEMBER)) != ROLE_SPECTATOR
        }
        ready_all = _travel_acks.issuperset(expected)
    _notify_worker("成员 {} 已确认旅行就绪 ({}/{})".format(
        _members.get(player_id, {}).get("name", player_id),
        len(_travel_acks), max(1, len(expected))))
    network._log("lobby: travel ack from {}".format(player_id))
    if ready_all:
        _travel_force_start()


def _travel_force_start(gen=None):
    """全部确认（或超时）→ 通知所有成员开始加载（v9.30 H-3/H-4/M-11 锁+代次+名单快照）"""
    global _travel_pending, _travel_active, _travel_arrived, _travel_go_ts
    global _travel_saved_speed, _travel_gen, _travel_go_members
    with _travel_lock:
        if gen is not None and gen != _travel_gen:
            return
        if not _travel_pending:
            return
        _travel_pending = False
        _travel_active = True
        _travel_arrived = {0} if network._is_host else set()
        _travel_go_ts = time.time()
        _travel_gen += 1
        with _members_lock:
            _travel_go_members = {
                pid for pid, m in _members.items()
                if m.get("online", True) and int(m.get("role", ROLE_MEMBER)) != ROLE_SPECTATOR
            }
            for m in _members.values():
                m["in_lot"] = False
        try:
            from multimod import clock_sync
            sp = clock_sync.get_current_speed()
            _travel_saved_speed = int(sp) if sp is not None else 1
        except Exception:
            _travel_saved_speed = 1
        _start_travel_timers()
    try:
        _cb = getattr(network, "_send_clock_broadcast", None)
        if _cb is not None:
            _cb(0)
    except Exception as e:
        network._log("lobby: travel clock lock error: {}".format(e))
    _notify_worker("✅ 全员确认完毕，可以同时旅行了！")
    network._log("lobby: travel go (gen={})".format(_travel_gen))
    network._broadcast({"type": "travel_go", "ts": _travel_go_ts})
    _write_state_file()


def report_travel_arrived(zone_id=None):
    """本机已到达新场景（游戏内场景切换完成时调用）

    v9.11: 场景切换完成后报告——房主收集全员抵达后广播 travel_all_arrived
    """
    global _members, _travel_arrived
    pid = network._my_player_id
    if pid in _members:
        _members[pid]["in_lot"] = True
    if network._is_host:
        # 房主自己抵达
        _travel_arrived.add(pid)
        network._log("lobby: host arrived zone={}".format(zone_id))
        _broadcast_state()
        _check_travel_all_arrived()
    else:
        if network._client_socket is not None:
            network._send_json(network._client_socket, {
                "type": "travel_arrived", "player": pid, "zone_id": zone_id})
            network._log("lobby: sent travel_arrived zone={}".format(zone_id))


def on_travel_arrived(player_id, zone_id=None):
    """房主收到成员抵达报告"""
    global _travel_arrived
    if not network._is_host:
        return
    if player_id in _members:
        _members[player_id]["in_lot"] = True
    _travel_arrived.add(player_id)
    _notify("成员 {} 已抵达新场景 ({}/{})".format(
        _members.get(player_id, {}).get("name", player_id),
        len(_travel_arrived), len(_members)))
    network._log("lobby: member {} arrived zone={}".format(player_id, zone_id))
    _broadcast_state()
    _check_travel_all_arrived()


def _check_travel_all_arrived():
    """房主：全员抵达 → 广播 travel_all_arrived（解除旅行锁定，v9.30 M-11 使用出发快照）"""
    global _travel_active, _travel_go_members
    if not _travel_active:
        return
    expected = _travel_go_members if _travel_go_members is not None else {
        pid for pid, m in _members.items()
        if m.get("online", True) and int(m.get("role", ROLE_MEMBER)) != ROLE_SPECTATOR
    }
    if _travel_arrived.issuperset(expected):
        _travel_active = False
        _travel_go_members = None
        _cancel_travel_timers()  # v9.25: 正常结束集中取消
        _notify_worker("✅ 全员已到达新场景，继续游戏！")
        network._log("lobby: travel all arrived")
        network._broadcast({"type": "travel_all_arrived", "ts": time.time()})
        try:
            with network._clients_lock:
                socks = [s for (s, _a) in list(network._clients.values())]
            for s in socks:
                network._send_world_snapshot(s)
        except Exception as e:
            network._log("travel snapshot refresh error: {}".format(e))
        _travel_restore_clock()
        _write_state_file()


def _travel_progress_check(final, gen=None):
    """房主：go 后分级检查（v9.22/v9.25/v9.30）"""
    global _travel_active, _travel_go_members
    if gen is not None and gen != _travel_gen:
        network._log("lobby: stale travel timer ignored (gen {} != {})".format(gen, _travel_gen))
        return
    if not _travel_active:
        return
    expected = _travel_go_members if _travel_go_members is not None else set(_members.keys())
    missing = [m.get("name", "玩家{}".format(pid))
               for pid, m in _members.items()
               if pid in expected and m.get("player_id", pid) not in _travel_arrived]
    if not missing:
        return
    if not final:
        _notify_worker("⏳ 旅行加载中：等待 {} ({}s)".format(
            ", ".join(missing), int(time.time() - _travel_go_ts)))
        network._log("lobby: travel progress missing: {}".format(missing))
        _write_state_file()
        return
    _travel_active = False
    _travel_go_members = None
    _cancel_travel_timers()
    _notify_worker("⚠️ 旅行超时：{} 未到达，已解除锁定".format(", ".join(missing)))
    network._log("lobby: travel missing: {}".format(missing))
    network._broadcast({"type": "travel_missing", "missing": missing})
    _travel_restore_clock()
    _write_state_file()


def on_travel_all_arrived(data):
    """客户端收到全员抵达 → 解除旅行锁定"""
    global _travel_active
    _travel_active = False
    _notify_worker("✅ 全员已到达新场景，继续游戏！")
    network._log("lobby: travel_all_arrived received")


def on_travel_missing(data):
    """客户端收到旅行超时提示（v9.30 M-12: host 端守卫）"""
    global _travel_active
    if network._is_host:
        network._log("lobby: dropped travel_missing on host side")
        return
    _travel_active = False
    missing = data.get("missing", [])
    _notify_worker("⚠️ 部分成员未到达：{}，已解除锁定".format(", ".join(missing)))
    network._log("lobby: travel_missing received")


def is_travel_active():
    """旅行锁定查询（sync.py 场景切换期间暂停位置同步）"""
    return _travel_active


def on_travel_req(data):
    """客户端收到旅行请求 → 自动确认或提示手动确认（v9.30 M-12: host 端守卫）"""
    global _travel_auto_ack
    if network._is_host:
        network._log("lobby: dropped travel_req on host side")
        return
    if _travel_auto_ack:
        if network._client_socket is not None:
            network._send_json(network._client_socket,
                               {"type": "travel_ack", "ts": time.time()}, prio=0)
        _notify_worker("🧳 房主发起共同旅行：已自动确认 ✅")
        network._log("lobby: travel_req auto-acked")
    else:
        _notify_worker("房主要求同步旅行：请输入 mp_travel_ack 确认")
        network._log("lobby: travel_req received (manual ack mode)")


def on_travel_go(data):
    """客户端收到放行 → 提示可以旅行了 + 进入锁定"""
    global _travel_active
    _travel_active = True
    _notify("✅ 全员就绪，请与房主同时旅行！")
    network._log("lobby: travel_go received")


def on_ready(player_id, ready):
    """客户端准备/取消 → 更新状态 + 广播（观战者忽略）"""
    if is_spectator(player_id):
        return
    with _members_lock:
        if player_id in _members:
            _members[player_id]["ready"] = bool(ready)
            name = _members[player_id]["name"]
        else:
            name = None
    if name is not None:
        network._log("lobby: {} ready={}".format(name, ready))
        _broadcast_state()


def on_in_lot(player_id, in_lot):
    """客户端报告进图/离开 → 更新状态 + 广播（观战者忽略）"""
    if is_spectator(player_id):
        return
    with _members_lock:
        if player_id in _members:
            _members[player_id]["in_lot"] = bool(in_lot)
            name = _members[player_id]["name"]
        else:
            name = None
    if name is not None:
        network._log("lobby: {} in_lot={}".format(name, in_lot))
        _broadcast_state()


def _active_player_clients():
    """在线且非房主、非观战者的成员列表（v9.30 M-8 + v9.40 观战豁免）。"""
    with _members_lock:
        return [
            m for pid, m in _members.items()
            if not m.get("is_host")
            and pid != 0
            and m.get("online", True)
            and int(m.get("role", ROLE_MEMBER)) != ROLE_SPECTATOR
        ]


def all_clients_ready():
    """所有在线非观战成员是否都已准备"""
    clients = _active_player_clients()
    if not clients:
        return True
    return all(m.get("ready") for m in clients)


def all_clients_in_lot():
    """所有在线非观战成员是否都已进入家庭地段"""
    clients = _active_player_clients()
    if not clients:
        return True
    return all(m.get("in_lot") for m in clients)


def all_mods_consistent():
    """v9.50: 判断非观战成员 Mod 一致性状态，返回 (bool ok, list mismatch_names)。"""
    bad = []
    for m in _active_player_clients():
        st = m.get("mods_ok")
        if _require_mods_match:
            if st is not True:
                bad.append(m.get("name", str(m.get("player_id"))))
        elif st is False:
            bad.append(m.get("name", str(m.get("player_id"))))
    return (len(bad) == 0), bad


# ============ 存档同步流程 ============
def host_start_save_sync(filename=None):
    """房主开始存档同步（v9.30 H-2/H-8: 角色校验 + 等客机 save_sync_ack 再授权）。"""
    global _save_sync_phase, _save_sync_acks, _start_granted
    if not network._is_host:
        _notify("只有房主可以同步存档")
        return False
    if not all_clients_ready():
        _notify("等待所有成员准备就绪后才能同步存档!")
        network._log("lobby: save sync blocked, not all ready")
        return False

    target_file = filename or _pick_latest_save()
    alive = _active_player_clients()
    if target_file:
        ok, desc = host_send_save_file(target_file)
        if not ok:
            _notify("存档发送失败: {}".format(desc))
            return False
        if not alive:
            # 无在线参战客机 → 直接完成
            _save_sync_phase = "done"
            _start_granted = True
            _broadcast_state()
        else:
            # v9.30 H-2: 等客机校验落盘并返回 save_sync_ack
            _save_sync_phase = "waiting_ack"
            _save_sync_acks = set()
            _start_granted = False
            _broadcast_state()
        return True

    # 完全无存档 → 旧确认流程（退化）
    _save_sync_phase = "waiting_ack"
    _save_sync_acks = set()
    _start_granted = False
    network._broadcast({"type": "save_sync_req"})
    _notify("已发送存档同步请求，等待成员确认...")
    network._log("lobby: save sync requested")
    _broadcast_state()
    return True


def on_save_sync_ack(player_id, data=None):
    """客户端确认收到同步请求或存档写盘结果（v9.30 H-2/M-8）。"""
    global _save_sync_phase, _start_granted
    if _save_sync_phase != "waiting_ack":
        return
    if isinstance(data, dict) and data.get("ok") is False:
        _save_sync_phase = "idle"
        _start_granted = False
        _save_sync_acks.clear()
        _notify_worker("客机 {} 存档校验失败（{}），请重发".format(
            _members.get(player_id, {}).get("name", player_id),
            data.get("reason", "sha256_mismatch")))
        _broadcast_state()
        return
    _save_sync_acks.add(player_id)
    alive_pids = {m["player_id"] for m in _active_player_clients()}
    network._log("lobby: save sync ack from pid={} ({}/{})".format(
        player_id, len(_save_sync_acks & alive_pids), len(alive_pids)))
    if alive_pids and _save_sync_acks.issuperset(alive_pids):
        _save_sync_phase = "done"
        _start_granted = True
        network._broadcast({"type": "save_sync_done"})
        _notify_worker("存档同步完成! 所有成员现在可以开始游戏")
        network._log("lobby: save sync done, start granted")
        _broadcast_state()


def host_start_game(force=False):
    """房主开始游戏（v9.30 H-8 + v9.50 Mod 一致性拦截）。"""
    if not network._is_host:
        _notify("只有房主可以开始游戏")
        return False
    if not _start_granted:
        _notify("先完成存档同步后才能开始游戏!")
        network._log("lobby: start blocked, no save sync")
        return False
    if not force:
        mods_ok, bad_mods = all_mods_consistent()
        if not mods_ok:
            _notify("Mod 不一致，无法开始: {}（可用 mp_start force 强制开局）".format(", ".join(bad_mods)))
            network._log("lobby: start blocked, mod mismatch: {}".format(bad_mods))
            return False
    if not all_clients_in_lot():
        _notify("等待所有成员进入家庭后再开始游戏!")
        network._log("lobby: start blocked, not all in lot")
        return False
    network._broadcast({"type": "start_game"})
    try:
        network._send_clock_broadcast(1)
    except Exception as e:
        network._log("lobby: start clock broadcast error: {}".format(e))
    _notify("游戏开始!")
    network._log("lobby: game started")
    return True


# ============ 本地状态上报 ============
def report_my_ready(ready):
    """本机准备/取消（客机 → 发给主机；主机 → 自己更新）"""
    global _members
    pid = network._my_player_id
    if pid in _members:
        _members[pid]["ready"] = bool(ready)
    if network._is_host:
        network._log("lobby: host ready={}".format(ready))
        _broadcast_state()
    else:
        if network._client_socket is not None:
            network._send_json(network._client_socket, {"type": "ready", "ready": bool(ready)}, prio=0)
            network._log("lobby: sent ready={}".format(ready))


def report_my_in_lot(in_lot):
    """本机进图状态（客机 → 发给主机；主机 → 自己更新 + 检查门槛）"""
    global _members
    pid = network._my_player_id
    if pid in _members:
        _members[pid]["in_lot"] = bool(in_lot)
    if network._is_host:
        network._log("lobby: host in_lot={}".format(in_lot))
        _broadcast_state()
        # 进图门槛：房主进入家庭地段时检查成员是否全进
        if in_lot and not all_clients_in_lot():
            missing = [m["name"] for m in _members.values() if not m["is_host"] and not m["in_lot"]]
            _notify("等待成员进入家庭: {}".format(", ".join(missing)))
            network._log("lobby: host in lot, waiting: {}".format(missing))
    else:
        if network._client_socket is not None:
            network._send_json(network._client_socket, {"type": "in_lot", "in_lot": bool(in_lot)})
            network._log("lobby: sent in_lot={}".format(in_lot))


# ============ 消息处理（network._process_incoming 分发）============
def _reject_hello(sender_pid, payload):
    """v9.30 S-8/H-7: 统一 hello 拒绝逻辑 + 失败次数限流关连接。"""
    network._log("lobby: hello rejected from pid={} ({})".format(
        sender_pid, payload.get("type")))
    entry = None
    try:
        lock = getattr(network, "_clients_lock", None)
        clients = getattr(network, "_clients", {})
        if lock is not None:
            with lock:
                entry = clients.get(sender_pid)
        else:
            entry = clients.get(sender_pid)
    except Exception:
        entry = None
    if entry is not None:
        try:
            network._send_json(entry[0], payload)
        except Exception:
            pass
    _hello_fail_counts[sender_pid] = _hello_fail_counts.get(sender_pid, 0) + 1
    if _hello_fail_counts[sender_pid] >= _HELLO_FAIL_LIMIT:
        network._log("lobby: too many rejected hellos ({}), closing pid={}".format(
            _hello_fail_counts[sender_pid], sender_pid))
        if entry is not None:
            try:
                entry[0].close()
            except Exception:
                pass


def process_message(data, sender_pid=None):
    """处理房间系统消息（v9.30/v9.40/v9.50/v9.80）"""
    global _members, _save_sync_phase, _start_granted, _room_generation
    mtype = data.get("type")
    try:
        if mtype == "hello":
            name = data.get("name", "玩家")
            ip = data.get("ip", "")
            password = data.get("password", "")
            role = ROLE_SPECTATOR if data.get("spectator") else data.get("role", ROLE_MEMBER)
            req_code = str(data.get("room_code", "") or "").upper()
            if sender_pid is not None:
                try:
                    client_ver = int(data.get("proto_version", 0) or 0)
                except (TypeError, ValueError):
                    client_ver = 0
                if client_ver != network.PROTO_VERSION:
                    network._log("lobby: version mismatch client={} host={} from {}".format(
                        client_ver, network.PROTO_VERSION, ip))
                    _reject_hello(sender_pid, {
                        "type": "version_mismatch",
                        "client_ver": client_ver,
                        "host_ver": network.PROTO_VERSION,
                    })
                    return
                if req_code and ROOM_CODE and req_code != ROOM_CODE:
                    _reject_hello(sender_pid, {"type": "join_rejected", "reason": "房间码错误"})
                    return
                if ROOM_VISIBILITY == "private" and not _hmac_mod.compare_digest(
                    str(password or ""), str(ROOM_PASSWORD)
                ):
                    network._log("lobby: join rejected (bad password) from {}".format(ip))
                    _reject_hello(sender_pid, {"type": "join_rejected", "reason": "房间密码错误"})
                    return
                # v9.40: 被踢 60s 冷却校验
                now = time.time()
                peer_ip = ip
                try:
                    entry = network._clients.get(sender_pid)
                    if entry and isinstance(entry[1], (tuple, list)) and entry[1]:
                        peer_ip = str(entry[1][0])
                except Exception:
                    pass
                clean_n = (name or "").strip()[:16]
                if (_kicked_bans.get(("ip", peer_ip), 0) > now
                        or (clean_n and _kicked_bans.get(("name", clean_n), 0) > now)):
                    _reject_hello(sender_pid, {"type": "join_rejected", "reason": "你刚被移出房间，请稍后再试"})
                    return

                accepted, seat_restored = on_hello(
                    sender_pid, name, ip, role=role, room_code=req_code or ROOM_CODE)
                if not accepted:
                    return
                _hello_fail_counts.pop(sender_pid, None)
                try:
                    c_nonce = str(data.get("client_nonce", "")).encode()
                    h_nonce = network._conn_nonces.get(sender_pid)
                    if c_nonce and h_nonce:
                        network._hmac_keys[sender_pid] = network._derive_hmac_key(ROOM_PASSWORD, c_nonce, h_nonce)
                        network._log("HMAC key derived (host, {}B)".format(len(network._hmac_keys[sender_pid])))
                except Exception as e:
                    network._log("hmac derive error: {}".format(e))
                if network._client_socket is None and sender_pid in network._clients:
                    sock = network._clients[sender_pid][0]
                    _h_nonce = network._conn_nonces.get(sender_pid) or b""
                    network._send_json(sock, {
                        "type": "welcome",
                        "player_id": sender_pid,
                        "host_nonce": _h_nonce.decode("utf-8"),
                        "seat_restored": seat_restored,
                        "role": _members.get(sender_pid, {}).get("role", ROLE_MEMBER),
                    })
                    network._send_json(sock, {
                        "type": "lobby",
                        "members": _members_snapshot(),
                        "generation": _room_generation,
                        "save_sync_phase": _save_sync_phase,
                        "start_granted": _start_granted,
                        "room_code": ROOM_CODE,
                        "room_visibility": ROOM_VISIBILITY,
                    })
                    # v9.80: 首次/重连完整重对齐（世界快照 + 位置基准重置 + 挂起同步续传）
                    try:
                        network._send_world_snapshot(sock)
                    except Exception as e:
                        network._log("world_snapshot send error: {}".format(e))
                    try:
                        from multimod import sync
                        sync.reset_pos_baseline("member joined pid={}".format(sender_pid))
                    except Exception as e:
                        network._log("pos baseline reset error: {}".format(e))
                    if _save_sync_phase == "waiting_ack":
                        try:
                            network._send_json(sock, {"type": "save_sync_req"})
                        except Exception:
                            pass
                    elif seat_restored and _save_sync_phase == "done":
                        try:
                            network._send_json(sock, {"type": "save_sync_done"})
                        except Exception:
                            pass
            return

        if mtype == "join_rejected":
            _notify_worker("加入被拒绝: {}".format(data.get("reason", "")))
            with _members_lock:
                _members = {}
            _write_state_file()
            network._log("lobby: join rejected")
            return

        if mtype == "version_mismatch":
            _notify_worker("⚠️ 协议版本不兼容：你的 mod v{} 与房主 v{} 不匹配，请双方更新到同一版本".format(
                data.get("client_ver", "?"), data.get("host_ver", "?")))
            with _members_lock:
                _members = {}
            _write_state_file()
            network._log("lobby: version mismatch received")
            return

        if mtype == "welcome":
            network._my_player_id = int(data.get("player_id", 0))
            # v9.30 S-1: 客机用本次 hello 实际发送的密码派生 HMAC key（不能读主机全局 ROOM_PASSWORD）
            try:
                h_nonce = str(data.get("host_nonce", "")).encode()
                c_nonce = network._my_nonce
                if h_nonce and c_nonce:
                    _pw = getattr(network, "_pending_hello_password", "") or ""
                    if not _pw:
                        try:
                            _cfg = network._load_launcher_config() or {}
                            _pw = _cfg.get("password", "")
                        except Exception:
                            _pw = ""
                    network._peer_nonce = h_nonce
                    network._hmac_keys[network._my_player_id] = network._derive_hmac_key(_pw, c_nonce, h_nonce)
                    network._log("HMAC key derived (client, {}B)".format(len(network._hmac_keys[network._my_player_id])))
            except Exception as e:
                network._log("hmac derive error: {}".format(e))
            network._log("lobby: got player_id={}".format(network._my_player_id))
            with _members_lock:
                _members[network._my_player_id] = {
                    "player_id": network._my_player_id,
                    "name": _get_player_name(),
                    "ip": "",
                    "role": int(data.get("role", ROLE_MEMBER)),
                    "ready": False,
                    "in_lot": False,
                    "is_host": False,
                    "online": True,
                    "last_seen": time.time(),
                }
            _write_state_file()
            start_heartbeat()
            try:
                from multimod import sync
                sync.reset_pos_baseline("client welcome pid={}".format(network._my_player_id))
            except Exception as e:
                network._log("pos baseline reset error: {}".format(e))
            return

        if mtype == "lobby":
            # v9.30 S-5: 房主绝不接受客机发来的 lobby 帧（防御纵深）
            if network._is_host:
                network._log("lobby: dropped lobby msg on host side")
                return
            new_members = {}
            for m in data.get("members", []):
                try:
                    new_members[int(m["player_id"])] = m
                except (KeyError, TypeError, ValueError):
                    continue
            with _members_lock:
                _members = new_members
            if "generation" in data:
                _room_generation = int(data.get("generation", _room_generation))
            _save_sync_phase = data.get("save_sync_phase", "idle")
            _start_granted = data.get("start_granted", False)
            global _travel_board
            _travel_board = data.get("travel")
            _write_state_file()
            network._log("lobby: received state, {} members".format(len(_members)))
            return

        if mtype == "spectator_join":
            if network._is_host and sender_pid is not None:
                is_spec = bool(data.get("spectator", True))
                grant_role(sender_pid, ROLE_SPECTATOR if is_spec else ROLE_MEMBER)
            return

        if mtype == "perm_grant":
            if not network._is_host:
                pid = int(data.get("player_id", -1))
                role = int(data.get("role", ROLE_MEMBER))
                with _members_lock:
                    if pid in _members:
                        _members[pid]["role"] = role
                _write_state_file()
                if pid == network._my_player_id:
                    _notify_worker("你的房间权限已变更为 role={}".format(role))
            return

        if mtype == "seat_reserved":
            if not network._is_host:
                ttl = int(data.get("ttl", SEAT_RESERVE_SECONDS))
                _notify_worker("你的席位将保留 {}s，可快速重连恢复进度".format(ttl))
            return

        if mtype == "room_list_req":
            if network._is_host and sender_pid is not None:
                rooms = network.get_discovered_rooms()
                entries = [RoomListEntry(
                    room_code=ROOM_CODE,
                    name=_get_player_name(),
                    host_ip=_collect_local_addrs().split(";")[0] if _collect_local_addrs() else "",
                    room_port=network._host_port,
                    players=len(_members),
                    max_players=MAX_PLAYERS,
                    has_password=(ROOM_VISIBILITY == "private"),
                    state=_save_sync_phase,
                    ts=time.time(),
                ).to_dict()]
                for rip, rinfo in rooms.items():
                    entries.append(RoomListEntry(
                        room_code=rinfo.get("room_code", ""),
                        name=rinfo.get("name", "?"),
                        host_ip=rip,
                        room_port=int(rinfo.get("room_port", network.DEFAULT_PORT)),
                        players=int(rinfo.get("players", 0)),
                        max_players=int(rinfo.get("max_players", MAX_PLAYERS)),
                        has_password=bool(rinfo.get("has_password", False)),
                        mods_hash=rinfo.get("mods_hash", ""),
                        state=rinfo.get("state", "waiting"),
                        ts=float(rinfo.get("ts", time.time())),
                    ).to_dict())
                with network._clients_lock:
                    entry = network._clients.get(sender_pid)
                    sock = entry[0] if entry else None
                if sock is not None:
                    network._send_json(sock, {"type": "room_list", "rooms": entries})
            return

        if mtype == "room_list":
            if not network._is_host:
                network._log("lobby: received room_list ({} rooms)".format(len(data.get("rooms", []))))
            return

        if mtype == "ready":
            # 主机收到客户端准备状态
            if network._is_host and sender_pid is not None:
                on_ready(sender_pid, data.get("ready", False))
            return

        if mtype == "in_lot":
            # 主机收到客户端进图状态
            if network._is_host and sender_pid is not None:
                on_in_lot(sender_pid, data.get("in_lot", False))
            return

        if mtype == "travel_ack":
            if network._is_host and sender_pid is not None:
                on_travel_ack(sender_pid)
            return

        if mtype == "travel_arrived":
            if network._is_host and sender_pid is not None:
                on_travel_arrived(sender_pid, data.get("zone_id"))
            return

        if mtype == "travel_all_arrived":
            if not network._is_host:
                on_travel_all_arrived(data)
            return

        if mtype == "travel_missing":
            if not network._is_host:
                on_travel_missing(data)
            return

        if mtype == "heartbeat":
            if network._is_host and sender_pid is not None:
                on_heartbeat(sender_pid)
            return

        if mtype == "leave":
            if network._is_host and sender_pid is not None:
                on_leave(sender_pid)
            return

        if mtype == "kicked":
            _notify_worker("你已被移出房间: {}".format(data.get("reason", "")))
            with _members_lock:
                _members = {}
            _write_state_file()
            network._log("lobby: kicked from room")
            return

        if mtype == "save_chunk":
            on_save_chunk(data)
            return

        if mtype == "save_resend_req":
            if network._is_host:
                filename = data.get("filename", "")
                missing = data.get("missing", [])
                _resend_save_chunks(filename, missing)
            return

        if mtype == "save_chunk_done":
            on_save_chunk_done(data)
            return

        if mtype == "save_sync_req":
            _notify_worker("房主请求同步存档，正在确认...")
            if network._client_socket is not None:
                network._send_json(network._client_socket, {"type": "save_sync_ack", "ok": True})
            network._log("lobby: save sync ack sent")
            return

        if mtype == "save_sync_ack":
            if network._is_host and sender_pid is not None:
                on_save_sync_ack(sender_pid, data)
            return

        if mtype == "save_sync_done":
            _save_sync_phase = "done"
            _start_granted = True
            _write_state_file()
            _notify_worker("存档同步完成! 可以开始游戏")
            network._log("lobby: save sync done (client)")
            return

        if mtype == "start_game":
            _notify_worker("房主已开始游戏!")
            network._log("lobby: game start received (client)")
            try:
                from multimod import clock_sync
                speed = data.get("speed", 1)
                clock_sync.apply_remote_clock(speed)
                network._log("lobby: client clock applied speed={}".format(speed))
            except Exception as e:
                network._log("lobby: client clock apply error: {}".format(e))
            return
    except Exception as e:
        network._log("lobby process error: {}".format(e))


# ============ 命令 ============
@sims4.commands.Command('mp_ready', command_type=sims4.commands.CommandType.Live)
def mp_ready(_connection=None):
    """标记自己已准备"""
    report_my_ready(True)
    _safe_output(_connection, "✅ 已准备")


@sims4.commands.Command('mp_unready', command_type=sims4.commands.CommandType.Live)
def mp_unready(_connection=None):
    """取消准备"""
    report_my_ready(False)
    _safe_output(_connection, "已取消准备")


@sims4.commands.Command('mp_syncsave', command_type=sims4.commands.CommandType.Live)
def mp_syncsave(filename=None, _connection=None):
    """房主：同步存档（需所有非房主已准备）

    mp_syncsave               → 旧确认流程
    mp_syncsave Slot_1.save   → 直接发送指定存档文件（SimSync 模式）
    """
    if not network._is_host:
        _safe_output(_connection, "只有房主可以同步存档")
        return
    ok = host_start_save_sync(filename)
    _safe_output(_connection, "已请求同步存档" if ok else "同步存档失败（成员未全准备）")


@sims4.commands.Command('mp_saves', command_type=sims4.commands.CommandType.Live)
def mp_saves(_connection=None):
    """列出 Saves 目录的存档文件（房主选择要发送的存档）"""
    output = sims4.commands.CheatOutput(_connection)
    try:
        os.makedirs(SAVES_DIR, exist_ok=True)
        files = sorted(os.listdir(SAVES_DIR))
        saves = [f for f in files if f.endswith(".save") and not f.endswith(".bak")]
        output("Saves 目录存档 ({}):".format(len(saves)))
        for s in saves[:20]:
            size = os.path.getsize(os.path.join(SAVES_DIR, s)) / 1024
            output("  {} ({:.0f}KB)".format(s, size))
    except Exception as e:
        output("读取存档目录失败: {}".format(e))
    network._log("mp_saves listed")


@sims4.commands.Command('mp_start', command_type=sims4.commands.CommandType.Live)
def mp_start(mode="", _connection=None):
    """房主：开始游戏（需存档同步完成 + Mod 一致 + 所有成员进图；mp_start force 可强开）"""
    if not network._is_host:
        _safe_output(_connection, "只有房主可以开始游戏")
        return
    ok = host_start_game(force=(str(mode).strip().lower() == "force"))
    _safe_output(_connection, "游戏开始!" if ok else "无法开始（未同步存档/Mod不一致或成员未进图）")


@sims4.commands.Command('mp_role', command_type=sims4.commands.CommandType.Live)
def mp_role(player_id=None, role="subhost", _connection=None):
    """v9.40 房主授予成员权限: mp_role <player_id> <subhost|member|spectator>"""
    if not network._is_host:
        _safe_output(_connection, "只有房主可设置权限")
        return
    try:
        pid = int(player_id)
    except Exception:
        _safe_output(_connection, "用法: mp_role <player_id> <subhost|member|spectator>")
        return
    role_map = {
        "subhost": ROLE_SUBHOST, "1": ROLE_SUBHOST,
        "member": ROLE_MEMBER, "2": ROLE_MEMBER,
        "spectator": ROLE_SPECTATOR, "3": ROLE_SPECTATOR,
    }
    r = role_map.get(str(role).strip().lower())
    if r is None:
        _safe_output(_connection, "未知角色: {}".format(role))
        return
    ok = grant_role(pid, r)
    _safe_output(_connection, "权限设置成功" if ok else "权限设置失败")


@sims4.commands.Command('mp_modsync', command_type=sims4.commands.CommandType.Live)
def mp_modsync(action="check", _connection=None):
    """v9.50 Mod 一致性校验命令: mp_modsync [check|strict|relaxed]"""
    global _require_mods_match
    act = str(action or "check").strip().lower()
    if act == "strict":
        _require_mods_match = True
        _safe_output(_connection, "已启用严格 Mod 一致性拦截")
        return
    if act == "relaxed":
        _require_mods_match = False
        _safe_output(_connection, "已关闭严格 Mod 一致性拦截")
        return
    try:
        from multimod import mod_sync
        if network._is_host:
            mf = mod_sync.refresh_host_manifest(room_code=ROOM_CODE)
            _safe_output(_connection, "已扫描 {} 个 Mod (hash={})".format(
                len(mf.entries), mf.manifest_hash()[:8]))
        else:
            mod_sync.request_manifest()
            _safe_output(_connection, "已向房主请求 Mod manifest")
    except Exception as e:
        _safe_output(_connection, "Mod 同步失败: {}".format(e))


@sims4.commands.Command('mp_lobby', command_type=sims4.commands.CommandType.Live)
def mp_lobby(_connection=None):
    """查看房间状态"""
    output = sims4.commands.CheatOutput(_connection)
    output("=== 房间状态 ({}人) 房间码: {} ===".format(len(_members), ROOM_CODE or "无"))
    for pid, m in list(_members.items()):
        output("  [{}] {} 准备={} 进图={} 在线={} {}".format(
            "房主" if m.get("is_host") else "成员", m.get("name", "玩家{}".format(pid)),
            "✅" if m.get("ready") else "❌", "✅" if m.get("in_lot") else "❌",
            "🟢" if m.get("online") else "⚫",
            "(本机)" if m.get("player_id", pid) == network._my_player_id else ""))
    output("存档同步: {} | 开始权: {}".format(_save_sync_phase, _start_granted))
    network._log("mp_lobby: {} members".format(len(_members)))


@sims4.commands.Command('mp_leave', command_type=sims4.commands.CommandType.Live)
def mp_leave(_connection=None):
    """离开房间"""
    leave_room()
    _safe_output(_connection, "已离开房间")


@sims4.commands.Command('mp_code', command_type=sims4.commands.CommandType.Live)
def mp_code(_connection=None):
    """查看房间码"""
    output = sims4.commands.CheatOutput(_connection)
    output("房间码: {}".format(ROOM_CODE or "无（仅房主有）"))
    network._log("mp_code: {}".format(ROOM_CODE))


@sims4.commands.Command('mp_kick', command_type=sims4.commands.CommandType.Live)
def mp_kick(player_id=None, _connection=None):
    """房主踢人: mp_kick <player_id>"""
    if not network._is_host:
        _safe_output(_connection, "只有房主可以踢人")
        return
    try:
        pid = int(player_id)
    except Exception:
        _safe_output(_connection, "用法: mp_kick <player_id>（mp_lobby 查看 ID）")
        return
    ok = kick_member(pid)
    _safe_output(_connection, "已踢出" if ok else "踢人失败（ID 无效或为房主）")


@sims4.commands.Command('mp_promote', command_type=sims4.commands.CommandType.Live)
def mp_promote(player_id=None, _connection=None):
    """房主转交身份: mp_promote <player_id>（标记，需重建房间生效）"""
    if not network._is_host:
        _safe_output(_connection, "只有房主可以转交身份")
        return
    try:
        pid = int(player_id)
    except Exception:
        _safe_output(_connection, "用法: mp_promote <player_id>")
        return
    ok = promote_member(pid)
    _safe_output(_connection, "已转交" if ok else "转交失败")


@sims4.commands.Command('mp_travel', command_type=sims4.commands.CommandType.Live)
def mp_travel(_connection=None):
    """房主发起旅行同步（双端确认，防黑屏）: mp_travel"""
    if not network._is_host:
        _safe_output(_connection, "只有房主可以发起旅行同步")
        return
    host_start_travel()
    _safe_output(_connection, "旅行同步已发起，等待成员确认...")


@sims4.commands.Command('mp_travel_ack', command_type=sims4.commands.CommandType.Live)
def mp_travel_ack(_connection=None):
    """成员确认旅行就绪: mp_travel_ack"""
    if network._is_host:
        _safe_output(_connection, "房主无需确认")
        return
    if not network._client_socket:
        _safe_output(_connection, "未连接房间")
        return
    network._send_json(network._client_socket, {"type": "travel_ack", "ts": time.time()}, prio=0)
    _safe_output(_connection, "已确认旅行就绪，等待全员...")


@sims4.commands.Command('mp_travel_arrived', command_type=sims4.commands.CommandType.Live)
def mp_travel_arrived(zone_id="0", _connection=None):
    """到达新场景后报告（v9.11: 全员抵达确认，防黑屏/无限加载）: mp_travel_arrived"""
    report_travel_arrived(zone_id=int(zone_id) if str(zone_id).isdigit() else zone_id)
    _safe_output(_connection, "已报告抵达新场景，等待全员...")


@sims4.commands.Command('mp_travel_auto', command_type=sims4.commands.CommandType.Live)
def mp_travel_auto(_connection=None):
    """切换客机自动确认旅行（v9.22，默认开）: mp_travel_auto"""
    state = toggle_travel_auto_ack()
    _safe_output(_connection, "旅行自动确认: {}".format("开" if state else "关"))


@sims4.commands.Command('mp_follow_travel', command_type=sims4.commands.CommandType.Live)
def mp_follow_travel(_connection=None):
    """切换游戏内旅行自动跟随（v9.24，默认开）: mp_follow_travel

    开启时主机在游戏里旅行（手机选地点/点地图）会被自动检测，
    成员自动跟随到同一地点，全程无需任何命令。
    """
    global _follow_travel
    _follow_travel = not _follow_travel
    _notify("游戏内旅行跟随: {}".format("开" if _follow_travel else "关"))
    _write_state_file()
    _safe_output(_connection, "游戏内旅行跟随: {}".format("开" if _follow_travel else "关"))


def _safe_output(_connection, msg):
    try:
        if _connection is not None:
            sims4.commands.CheatOutput(_connection)(msg)
    except Exception:
        pass
    network._log("lobby cmd: {}".format(msg))


# ============ v9.19: 房间状态重置（第二次连接前清理残留） ============
def reset_room_state():
    """完全重置房间状态（双端都调用）——v9.19/v9.30 M-10 彻底清理所有残留状态。"""
    global _members, ROOM_CODE, ROOM_VISIBILITY, ROOM_PASSWORD
    global _save_sync_phase, _start_granted, _save_sync_acks
    global _travel_active, _travel_arrived, _travel_board, _travel_pending, _travel_acks
    global _travel_gen, _travel_go_members, _heartbeat_running, _chat_history
    global _room_generation, _reconnect_in_progress
    with _members_lock:
        _members = {}
    ROOM_CODE = ""
    ROOM_VISIBILITY = "public"
    ROOM_PASSWORD = ""
    _save_sync_phase = "idle"
    _start_granted = False
    _save_sync_acks = set()
    _heartbeat_running = False
    _reconnect_in_progress = False
    _room_generation = 0
    _reserved_seats.clear()
    _kicked_bans.clear()
    _hello_fail_counts.clear()
    _recv_save_cache.clear()
    _chat_history = []
    # v9.22: 旅行状态一并清理（否则二次联机残留"旅行中"锁死位置同步）
    _travel_active = False
    _travel_arrived = set()
    _travel_board = None
    _travel_pending = False
    _travel_acks = set()
    _travel_go_members = None
    # v9.25: 取消挂着的旅行 Timer + 代次自增作废游离定时器
    _travel_gen += 1
    _cancel_travel_timers()
    # v9.24: 主机 zone 基线重置（新会话首次进图重新建基线，不算旅行）
    try:
        network._last_zone_id = None
    except Exception:
        pass
    try:
        from multimod import mod_sync
        mod_sync.reset_state()
    except Exception:
        pass
    _write_state_file()
    network._log("lobby: room state reset")


@sims4.commands.Command('mp_reset', command_type=sims4.commands.CommandType.Live)
def mp_reset(_connection=None):
    """重置房间状态（用于第二次联机前清理残留）"""
    reset_room_state()
    _safe_output(_connection, "房间状态已重置")
