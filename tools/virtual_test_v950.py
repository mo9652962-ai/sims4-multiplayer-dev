# -*- coding: utf-8 -*-
"""v9.50 Mod 一致性同步虚拟测试：

A. ModManifest 扫描与 ModDiff 计算（缺失/多余/内容差异检测）
B. mods_manifest_req -> mods_manifest -> mods_mismatch 协议闭环与大厅开局阻断
C. mods_chunk_req -> mods_chunk -> mods_chunk_done 流式暂存与 SHA256 校验
D. 安全路径防穿越（_safe_mod_rel_path 拒绝 ../、绝对路径、SimSync_Stage 自循环）
E. apply_staged_mods() 从 SimSync_Stage 应用到 Mods 并保留 .bak
"""
import sys
import os
import tempfile
import shutil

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

from multimod import network, lobby, mod_sync
from multimod.v10_data_structures import ModDiff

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
mod_sync._notify = lambda msg: None

root_tmp = tempfile.mkdtemp(prefix="simsync_v950_")
host_mods = os.path.join(root_tmp, "host_mods")
cli_mods = os.path.join(root_tmp, "cli_mods")
cli_stage = os.path.join(root_tmp, "cli_stage")
os.makedirs(host_mods, exist_ok=True)
os.makedirs(cli_mods, exist_ok=True)
os.makedirs(cli_stage, exist_ok=True)

try:
    with open(os.path.join(host_mods, "cool_mod.package"), "wb") as f:
        f.write(b"PKG_HOST_V1_" * 5000)  # ~60KB (>1 chunk)
    with open(os.path.join(host_mods, "same.package"), "wb") as f:
        f.write(b"SAME_BYTES")
    os.makedirs(os.path.join(host_mods, "SimSync_Stage"), exist_ok=True)
    with open(os.path.join(host_mods, "SimSync_Stage", "ignored.package"), "wb") as f:
        f.write(b"IGNORED")

    with open(os.path.join(cli_mods, "same.package"), "wb") as f:
        f.write(b"SAME_BYTES")
    with open(os.path.join(cli_mods, "extra_client.package"), "wb") as f:
        f.write(b"EXTRA")

    # ============ A: 扫描与比对 ============
    print("[A] ModManifest 扫描与 ModDiff")
    host_mf = mod_sync.scan_mods_manifest(mods_dir=host_mods, room_code="MOD950")
    cli_mf = mod_sync.scan_mods_manifest(mods_dir=cli_mods, room_code="MOD950")
    diff = ModDiff.compute(host_mf, cli_mf)
    host_paths = [e.rel_path for e in host_mf.entries]
    check("主机清单元包含 cool_mod.package 与 same.package 且跳过 SimSync_Stage",
          len(host_paths) == 2 and "cool_mod.package" in host_paths and "same.package" in host_paths)
    check("ModDiff 正确识别 missing/extra",
          diff.missing == ["cool_mod.package"] and diff.extra == ["extra_client.package"] and not diff.is_empty())

    # ============ B: 协议闭环与开局阻断 ============
    print()
    print("[B] mods_manifest / mods_mismatch 与开局阻断")
    mod_sync.reset_state()
    lobby.reset_room_state()
    network._is_host = True
    lobby.add_host_self()
    lobby.on_hello(1, "Client1", "10.0.0.50")
    lobby.on_ready(1, True)

    sent_to_cli = []
    sent_to_host = []
    orig_send = network._send_json
    orig_bcast = network._broadcast
    bcast_msgs = []
    network._broadcast = lambda p, exclude=None: bcast_msgs.append(p)
    sock_c = object()
    with network._clients_lock:
        network._clients[1] = (sock_c, ("10.0.0.50", 7660))

    # 主机处理 mods_manifest_req
    network._send_json = lambda sock, p, prio=1: sent_to_cli.append(p)
    mod_sync.refresh_host_manifest(mods_dir=host_mods)
    mod_sync.process_message({"type": "mods_manifest_req"}, sender_pid=1, mods_dir=host_mods)
    check("主机返回 mods_manifest", any(p.get("type") == "mods_manifest" for p in sent_to_cli))

    # 客机处理 mods_manifest
    mf_msg = next(p for p in sent_to_cli if p.get("type") == "mods_manifest")
    network._is_host = False
    network._client_socket = object()
    network._send_json = lambda sock, p, prio=1: sent_to_host.append(p)
    mod_sync.process_message(mf_msg, sender_pid=0, mods_dir=cli_mods)
    mm_msg = next((p for p in sent_to_host if p.get("type") == "mods_mismatch"), None)
    check("客机上报 mods_mismatch", mm_msg is not None and mm_msg["missing"] == ["cool_mod.package"])

    # 主机处理 mods_mismatch 并阻断未强制开始游戏
    network._is_host = True
    lobby._start_granted = True
    lobby.on_in_lot(1, True)
    mod_sync.process_message(mm_msg, sender_pid=1, mods_dir=host_mods)
    mods_ok_1, bad_1 = lobby.all_mods_consistent()
    check("Mod 不一致时 all_mods_consistent() 为 False", mods_ok_1 is False and bad_1 == ["Client1"])
    check("Mod 不一致时 host_start_game() 被阻断", lobby.host_start_game(force=False) is False)

    # ============ C: 分块暂存与校验 ============
    print()
    print("[C] mods_chunk_req -> 暂存与 SHA256 校验")
    sent_chunks = []
    network._send_json = lambda sock, p, prio=1: sent_chunks.append(p)
    mod_sync.process_message({"type": "mods_chunk_req", "rel_path": "cool_mod.package"}, sender_pid=1, mods_dir=host_mods)
    check("房主拆分成多块发送并附带 mods_chunk_done",
          sum(1 for p in sent_chunks if p.get("type") == "mods_chunk") >= 2
          and any(p.get("type") == "mods_chunk_done" for p in sent_chunks))

    # 客机接收暂存
    network._is_host = False
    for msg in sent_chunks:
        mod_sync.process_message(msg, sender_pid=0, stage_dir=cli_stage)
    staged_file = os.path.join(cli_stage, "cool_mod.package")
    check("客机完成 SHA256 验证并落盘到暂存区",
          os.path.isfile(staged_file) and open(staged_file, "rb").read() == b"PKG_HOST_V1_" * 5000)

    # ============ D: 安全路径校验 ============
    print()
    print("[D] 安全路径防护")
    check("拒绝 ../ 穿越", mod_sync._safe_mod_rel_path("../../evil.ts4script") is None)
    check("拒绝绝对路径", mod_sync._safe_mod_rel_path("C:\\evil.package") is None)
    check("拒绝 SimSync_Stage 自引用", mod_sync._safe_mod_rel_path("SimSync_Stage/x.package") is None)
    check("归一化合法子目录路径", mod_sync._safe_mod_rel_path("Sub\\valid.package") == "Sub/valid.package")

    # ============ E: 应用暂存 Mod + 一致放行 ============
    print()
    print("[E] apply_staged_mods 与全员一致放行")
    cnt, errs = mod_sync.apply_staged_mods(stage_dir=cli_stage, mods_dir=cli_mods)
    check("apply_staged_mods 成功移动暂存 Mod 到 Mods",
          cnt == 1 and not errs and os.path.isfile(os.path.join(cli_mods, "cool_mod.package")))

    network._is_host = True
    bcast_msgs.clear()
    mod_sync.process_message({"type": "mods_mismatch", "missing": [], "extra": [], "different": []}, sender_pid=1)
    mods_ok_2, bad_2 = lobby.all_mods_consistent()
    check("全员 Mod 一致后 all_mods_consistent 为 True 并广播 mods_sync_done",
          mods_ok_2 is True and not bad_2
          and any(p.get("type") == "mods_sync_done" for p in bcast_msgs))
    check("全员一致后 host_start_game() 允许开局", lobby.host_start_game(force=False) is True)

    with network._clients_lock:
        network._clients.pop(1, None)
    network._send_json = orig_send
    network._broadcast = orig_bcast
finally:
    shutil.rmtree(root_tmp, ignore_errors=True)

print()
print("=" * 50)
if failures:
    print("失败项:")
    for f_ in failures:
        print("  ❌", f_)
print("结果: {} 通过, {} 失败".format(pc, fc))
sys.exit(1 if fc else 0)
