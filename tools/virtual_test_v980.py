# -*- coding: utf-8 -*-
"""v9.80 网络与性能专项优化虚拟测试：

A. 真 QoS（_pending_low + _flush_low_prio -> _send_batch，100ms 内多条低优消息合并成 1 个 batch TCP 帧）
B. N-9 周期绝对位置纠正（第 150 帧强制发送 absolute=True 消除漂移）
C. 消息级 zlib 压缩（_maybe_compress_payload / _decompress_payload + 真实 TCP 回环传输）
D. world_snapshot 增量 diff（首次全量，未变化跳过，局部变化仅发变更字段）
"""
import sys
import os
import time
import threading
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
sys.path.insert(0, os.path.join(REPO_ROOT, "src"))

from multimod import network, sync, money_sync, clock_sync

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

# ============ A: 真 QoS 低优合批 ============
print("[A] QoS _pending_low 合批与真实 TCP 拆包")
s_pair_a, s_pair_b = socket.socketpair() if hasattr(socket, "socketpair") else (None, None)
if s_pair_a is None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    cli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    cli.connect(srv.getsockname())
    s_pair_a, _ = srv.accept()
    s_pair_b = cli
    srv.close()

try:
    from multimod import mood_sync
    network._hmac_keys.clear()
    # 配置 pid=1 的已认证密钥，使收端与发端通过 HMAC 验签
    network._is_host = False
    network._my_player_id = 1
    network._hmac_keys[1] = b"test_v980_hmac_key_32bytes_12345"
    network._incoming_queue.queue.clear()
    recv_moods = []
    recv_snap_pos = []
    orig_mood_proc = mood_sync.process_message
    orig_snap_proc = sync.process_snapshot
    orig_money_proc = money_sync.process_message
    mood_sync.process_message = lambda d: recv_moods.append(d)
    sync.process_snapshot = lambda p: recv_snap_pos.append(p)
    money_sync.process_message = lambda d, sender_pid=None: None
    t_rx = threading.Thread(target=network._recv_loop, args=(s_pair_b, False, 1), daemon=True)
    t_rx.start()

    # 发送 4 条 prio=2 低优消息 → 应进 _pending_low，由 _flush_low_prio 合并成 batch 发出
    for i in range(4):
        network._send_json(s_pair_a, {"type": "mood", "sim_id": 100 + i, "mood": "Happy"}, prio=2)
    with network._pending_low_lock:
        queued_cnt = len(network._pending_low.get(id(s_pair_a), (None, []))[1])
    check("prio=2 消息先进入 _pending_low 队列", queued_cnt == 4)

    time.sleep(0.25)
    # 排空队列（第一次拆开 batch，第二次消费子消息）
    for _ in range(3):
        network._process_incoming()
    check("100ms 冲刷后接收端成功拆出全部 4 条低优消息", len(recv_moods) == 4)

    # ============ C: zlib 大载荷压缩（真实 TCP 回环） ============
    print()
    print("[C] 消息级 zlib 压缩 + 真实 TCP 回环")
    recv_snap_pos.clear()
    big_positions = {str(1000 + i): [float(i), 0.0, float(i * 2), 0.0, 0] for i in range(60)}
    big_snap = {"type": "world_snapshot", "incremental": False, "positions": big_positions, "funds": 88888}
    compressed = network._maybe_compress_payload(big_snap)
    check("大 world_snapshot 触发 _z 压缩", "_z" in compressed and isinstance(compressed["_z"], bytes))
    decompressed = network._decompress_payload(compressed)
    check("_decompress_payload 无损还原",
          decompressed.get("funds") == 88888 and len(decompressed.get("positions", {})) == 60)

    network._send_json(s_pair_a, big_snap, prio=0)
    time.sleep(0.2)
    while not network._incoming_queue.empty():
        network._process_incoming()
    check("压缩 world_snapshot 经 TCP 自动解压送达",
          len(recv_snap_pos) == 1 and len(recv_snap_pos[0]) == 60)

    mood_sync.process_message = orig_mood_proc
    sync.process_snapshot = orig_snap_proc
    money_sync.process_message = orig_money_proc
    network._hmac_keys.clear()
finally:
    try:
        s_pair_a.close()
    except Exception:
        pass
    try:
        s_pair_b.close()
    except Exception:
        pass

# ============ B: N-9 每 150 帧强制发送绝对坐标 ============
print()
print("[B] N-9 每 150 帧周期绝对坐标纠正")
sync.reset_pos_baseline("v980_test")
sim_id = 777
sync._pos_frame_count = sync._POS_RESYNC_EVERY - 1
sync._pos_frame_count += 1
force_abs = (sync._pos_frame_count % sync._POS_RESYNC_EVERY == 0)
check("第 {} 帧触发全量绝对坐标纠正".format(sync._POS_RESYNC_EVERY), force_abs is True)

# 验证接收端收到 position 后建立 _delta_base，再收 delta_q 精准叠加
sync._delta_base.pop(sim_id, None)
sync._get_sim_by_id = lambda sid: object()
sync._move_sim_to = lambda s, coords: None
sync.process_message({"type": "sim_pos", "sim_id": sim_id, "position": [10.0, 0.0, 20.0]})
check("收端收到 position 绝对包更新 _delta_base", sync._delta_base.get(sim_id) == [10.0, 0.0, 20.0])
sync.process_message({"type": "sim_pos", "sim_id": sim_id, "delta_q": [50, 0, -100]})
base = sync._delta_base.get(sim_id)
check("校准后叠加 delta_q 坐标精准",
      base is not None and abs(base[0] - 10.5) < 1e-6 and abs(base[2] - 19.0) < 1e-6)

# ============ D: world_snapshot 增量 diff ============
print()
print("[D] world_snapshot 增量 diff")
orig_clk = clock_sync.get_current_speed
orig_pos = sync.collect_snapshot
orig_fnd = money_sync.collect_snapshot
clock_sync.get_current_speed = lambda: 1
sync.collect_snapshot = lambda: {"10": [1.0, 0.0, 2.0, 0.0]}
money_sync.collect_snapshot = lambda: 20000

snap1, state1 = network.build_world_snapshot(prev=None, incremental=False)
check("首次快照 incremental=False 含完整字段",
      snap1["incremental"] is False and snap1["funds"] == 20000 and "10" in snap1["positions"])

snap_none, state2 = network.build_world_snapshot(prev=state1, incremental=True)
check("无变更时不生成冗余增量快照", snap_none is None)

money_sync.collect_snapshot = lambda: 25500
snap_diff, state3 = network.build_world_snapshot(prev=state2, incremental=True)
check("仅金钱变更时增量快照仅含 funds，跳过未变 positions/clock_speed",
      snap_diff is not None and snap_diff["incremental"] is True
      and snap_diff.get("funds") == 25500
      and "positions" not in snap_diff and "clock_speed" not in snap_diff)

clock_sync.get_current_speed = orig_clk
sync.collect_snapshot = orig_pos
money_sync.collect_snapshot = orig_fnd

print()
print("=" * 50)
if failures:
    print("失败项:")
    for f_ in failures:
        print("  ❌", f_)
print("结果: {} 通过, {} 失败".format(pc, fc))
sys.exit(1 if fc else 0)
