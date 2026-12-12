# -*- coding: utf-8 -*-
"""v9.40 房间系统 2.0 虚拟测试：

A. 权限体系（ROLE_HOST / ROLE_SUBHOST / ROLE_MEMBER / ROLE_SPECTATOR + perm_grant + 副房主踢人越权拦截）
B. 观战者隔离（不阻塞 ready/in_lot，network._process_incoming 拦截观战者写操作）
C. 120s 断线保留席位（断开 → 重连恢复 ready/role；超时过期；kick 60s 禁止重入）
D. 大厅房间列表（RoomServer.snapshot + room_list_req/room_list）
E. 房间设置持久化（mp_room_persist.json 原子读写且不含密码）
"""
import sys
import os
import json
import time
import tempfile
import socket

os.environ["SIMSYNC_ALLOW_SELF"] = "1"


class _Commands:
    CommandType = type("CT", (), {"Live": 1, "Cheat": 2})

    def Command(self, name, command_type=None):
        def deco(fn):
            return fn
        return deco

    def CheatOutput(self, conn):
        return lambda msg: None


class _Sims4:
    commands = _Commands()


sys.modules["sims4"] = _Sims4()
sys.modules["sims4.commands"] = _Sims4.commands
sys.modules["services"] = type("services", (), {})
sys.modules["sims4"].services = sys.modules["services"]
sys.modules["autonomy"] = type("autonomy", (), {})
sys.modules["autonomy.settings"] = type("settings", (), {})
sys.modules["sims4.resources"] = type("resources", (), {})

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "src"))

from multimod import network, lobby
import room_protocol

pc = fc = 0
failures = []


def check(name, cond, note=""):
    global pc, fc
    if cond:
        pc += 1
        print("  ✅ " + name)
    else:
        fc += 1
        msg = name + (" | " + note if note else "")
        failures.append(msg)
        print("  ❌ " + msg)


network._log = lambda msg: None
network._notify = lambda msg: None
network._ensure_alarm = lambda: None
lobby._notify = lambda msg: None
lobby._write_state_file = lambda: None

# ============ A: 权限体系 ============
print("[A] 权限角色体系与 perm_grant")
lobby.reset_room_state()
network._is_host = True
lobby.add_host_self()
bcast = []
lobby._broadcast_state = lambda: None
orig_bcast = network._broadcast
network._broadcast = lambda p, exclude=None: bcast.append(p)

lobby.on_hello(1, "SubAlice", "10.0.0.10")
lobby.on_hello(2, "Bob", "10.0.0.11")
ok_grant = lobby.grant_role(1, room_protocol.ROLE_SUBHOST)
check("授予 SubAlice 副房主权限", ok_grant and lobby.can_manage_room(1) and not lobby.can_manage_room(2))
check("广播 perm_grant 消息", any(p.get("type") == "perm_grant" and p.get("player_id") == 1 for p in bcast))

# 副房主可踢普通成员，但不可踢房主/其他副房主
lobby.on_hello(3, "SubCara", "10.0.0.12")
lobby.grant_role(3, room_protocol.ROLE_SUBHOST)
check("副房主踢自己以外另一副房主被拒", lobby.kick_member(3, actor_pid=1) is False)
check("副房主踢房主(0)被拒", lobby.kick_member(0, actor_pid=1) is False)
check("副房主踢普通成员 Bob 允许", lobby.kick_member(2, actor_pid=1) is True and 2 not in lobby._members)

# RoomServer 权限同步
rs = room_protocol.RoomServer(port=0, host_name="HostA", room_code="RM2040")
rs.members[1] = {"pid": 1, "name": "Alice", "ip": "1.2.3.4", "is_host": False,
                 "role": room_protocol.ROLE_MEMBER, "ready": False, "mod_hash": "", "sock": None}
check("RoomServer.grant_role 修改成员 role", rs.grant_role(1, room_protocol.ROLE_SUBHOST)
      and rs.members[1]["role"] == room_protocol.ROLE_SUBHOST)
check("RoomServer 拒绝授予 pid=0 降权", rs.grant_role(0, room_protocol.ROLE_MEMBER) is False)

# ============ B: 观战者隔离 ============
print()
print("[B] 观战者门槛豁免与写操作拦截")
lobby.reset_room_state()
network._is_host = True
lobby.add_host_self()
lobby.on_hello(1, "Player1", "10.0.0.21")
lobby.on_ready(1, True)
lobby.on_in_lot(1, True)
lobby.on_hello(2, "Watcher", "10.0.0.22", role=room_protocol.ROLE_SPECTATOR)
check("观战者标识正确", lobby.is_spectator(2) is True)
check("观战者未准备也不阻塞 all_clients_ready", lobby.all_clients_ready() is True)
check("观战者未进图也不阻塞 all_clients_in_lot", lobby.all_clients_in_lot() is True)

# network._process_incoming 丢弃观战者的 sim_pos / buy_obj 等写同步，仅放行 _SPECTATOR_ALLOWED_TYPES
from multimod import sync
sync_calls = []
orig_sync_proc = sync.process_message
sync.process_message = lambda d: sync_calls.append(d)
network._incoming_queue.put(({"type": "sim_pos", "sim_id": 1, "x": 1, "y": 0, "z": 2}, 2))
network._process_incoming()
check("network 丢弃观战者写操作 sim_pos", len(sync_calls) == 0)

# 观战者允许发 chat / ping
chat_sent = []
orig_add_chat = lobby.add_chat
lobby.add_chat = lambda sender, text, pid=None: chat_sent.append((sender, text))
network._incoming_queue.put(({"type": "chat", "from": "Watcher", "text": "hello spectators"}, 2))
network._process_incoming()
check("network 放行观战者 chat", any(t == "hello spectators" for _, t in chat_sent))
lobby.add_chat = orig_add_chat
sync.process_message = orig_sync_proc

# ============ C: 120s 断线席位保留与重连恢复 ============
print()
print("[C] 120s 断线保留席位")
lobby.reset_room_state()
network._is_host = True
lobby.add_host_self()
lobby.on_hello(1, "ReconnUser", "10.0.0.31", role=room_protocol.ROLE_SUBHOST)
lobby.on_ready(1, True)
# 模拟异常断线（区别于 on_leave 主动退出）
lobby.on_client_disconnect(1)
check("断线后 _reserved_seats 记录席位", (lobby.ROOM_CODE, "ReconnUser") in lobby._reserved_seats)
# 120s 内重连
lobby.on_hello(4, "ReconnUser", "10.0.0.31")
check("重连恢复 ready 与 SUBHOST 权限",
      lobby._members.get(4, {}).get("ready") is True
      and lobby._members.get(4, {}).get("role") == room_protocol.ROLE_SUBHOST)

# 过期席位不被恢复
lobby._reserved_seats[(lobby.ROOM_CODE, "OldUser")] = {
    "name": "OldUser", "ip": "10.0.0.32", "role": room_protocol.ROLE_SUBHOST,
    "ready": True, "expires_at": time.time() - 5,
}
lobby.on_hello(5, "OldUser", "10.0.0.32")
check("超过 120s 席位不恢复旧权限/准备状态",
      lobby._members.get(5, {}).get("ready") is False
      and lobby._members.get(5, {}).get("role") == room_protocol.ROLE_MEMBER)

# ============ D: 大厅房间列表与 snapshot ============
print()
print("[D] 房间列表 snapshot 与 room_list_req")
rs2 = room_protocol.RoomServer(host_name="H2", room_code="LIST88", port=0, password="pw", max_players=4)
snap = rs2.snapshot()
check("snapshot 含 room_code/state/members/generation",
      snap["room_code"] == "LIST88" and snap["state"] == room_protocol.ROOM_WAITING
      and len(snap["members"]) == 1 and "generation" in snap)

lobby.reset_room_state()
network._is_host = True
lobby.add_host_self(visibility="public")
sent_direct = []
network._send_json = lambda sock, p, prio=1: sent_direct.append(p)
with network._clients_lock:
    network._clients[6] = (object(), ("10.0.0.40", 9000))
lobby.process_message({"type": "room_list_req"}, sender_pid=6)
check("room_list_req 返回 room_list",
      any(p.get("type") == "room_list" and len(p.get("rooms", [])) == 1 for p in sent_direct))
with network._clients_lock:
    network._clients.pop(6, None)

# ============ E: 房间设置持久化（无明文密码） ============
print()
print("[E] mp_room_persist.json 持久化")
orig_persist = lobby.ROOM_PERSIST_PATH
tmp_dir = tempfile.mkdtemp(prefix="simsync_v940_")
lobby.ROOM_PERSIST_PATH = os.path.join(tmp_dir, "mp_room_persist.json")
lobby.ROOM_CODE = "PERS99"
lobby.ROOM_VISIBILITY = "private"
lobby.ROOM_PASSWORD = "top_secret_never_save"
lobby._room_settings.max_players = 6
lobby._room_settings.allow_spectators = False
lobby.save_room_settings()
raw_persist = open(lobby.ROOM_PERSIST_PATH, "r", encoding="utf-8").read()
loaded_settings = lobby.load_room_settings()
check("mp_room_persist.json 成功写入且含设置字段",
      loaded_settings is not None and loaded_settings.max_players == 6 and loaded_settings.allow_spectators is False)
check("mp_room_persist.json 不包含明文密码", "top_secret_never_save" not in raw_persist)
lobby.ROOM_PERSIST_PATH = orig_persist
network._broadcast = orig_bcast

print()
print("=" * 50)
if failures:
    print("失败项:")
    for f_ in failures:
        print("  ❌", f_)
print("结果: {} 通过, {} 失败".format(pc, fc))
sys.exit(1 if fc else 0)
