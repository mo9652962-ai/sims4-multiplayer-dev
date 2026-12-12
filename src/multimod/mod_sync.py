# -*- coding: utf-8 -*-
"""Sims4Multiplayer v9.50 - Mod 一致性校验与分发模块

对应 docs/ROADMAP_V10.md §3（v9.50 Mod 同步）与 docs/v10_data_structures.py。
Python 3.7+ 兼容（仅 stdlib），可在游戏内 mod 与启动器/测试环境运行。

设计要点:
1. Mods/ 扫描生成 ModManifest（采样/全量 SHA256，大文件首尾 1MB + size）。
2. 客机对比差异 → 上报 mods_mismatch → 阻断未对齐成员的开始游戏门槛。
3. 缺失/差异 mod 分块传输（复用 base64 + SHA256 校验骨架）。
4. 接收文件只落盘到 Mods/SimSync_Stage/ 暂存区（路径白名单 + realpath 守卫），
   由启动器在游戏未运行时确认应用，避免运行期覆盖锁定 .package 导致崩溃。
"""
import base64
import hashlib
import os
import re
import threading
import time

try:
    from multimod import network
except Exception:
    network = None

from multimod.v10_data_structures import (
    MOD_ALLOWED_SUFFIXES,
    MOD_FULL_HASH_LIMIT,
    ModDiff,
    ModEntry,
    ModManifest,
    ModSyncProgress,
    hash_mod_file,
)

DOCS_DIR = os.path.join(
    os.path.expanduser("~"), "Documents", "Electronic Arts", "The Sims 4"
)
MODS_DIR = os.path.join(DOCS_DIR, "Mods")
STAGE_DIR = os.path.join(MODS_DIR, "SimSync_Stage")

MOD_CHUNK_SIZE = 64 * 1024
_MAX_MOD_CHUNKS = 20000
_MAX_RECV_MODS = 8
_SAFE_PART_RE = re.compile(r"^[A-Za-z0-9_.\-\u4e00-\u9fff ()\[\]]+$")

_host_manifest = None          # type: ModManifest
_remote_host_manifest = None   # type: ModManifest
_last_diff = None              # type: ModDiff
_mods_synced = False
_recv_mod_cache = {}           # rel_path -> dict
_mod_progress = {}             # rel_path -> ModSyncProgress
_lock = threading.Lock()


def _log(msg):
    if network is not None:
        try:
            network._log(msg)
            return
        except Exception:
            pass


def _notify(msg):
    if network is not None:
        try:
            fn = getattr(network, "notify_async", None) or getattr(network, "_notify", None)
            if fn:
                fn(msg)
        except Exception:
            pass


def _safe_mod_rel_path(rel_path):
    """校验 mod 相对路径安全性（防路径穿越 / 绝对路径 / 非白名单后缀）。"""
    if not isinstance(rel_path, str):
        return None
    norm = rel_path.replace("\\", "/").strip()
    if not norm or norm.startswith("/") or ":" in norm:
        _log("mod_sync: unsafe rel_path rejected: {!r}".format(rel_path))
        return None
    parts = [p for p in norm.split("/") if p != ""]
    if not parts:
        return None
    for part in parts:
        if part in (".", "..") or "\x00" in part:
            _log("mod_sync: traversal rel_path rejected: {!r}".format(rel_path))
            return None
        if not _SAFE_PART_RE.match(part):
            _log("mod_sync: invalid char in rel_path rejected: {!r}".format(rel_path))
            return None
    clean = "/".join(parts)
    if not clean.lower().endswith(MOD_ALLOWED_SUFFIXES):
        _log("mod_sync: suffix not allowed: {!r}".format(clean))
        return None
    if clean.startswith("SimSync_Stage/") or clean.startswith("mp_"):
        return None
    return clean


def _is_within_dir(base_dir, target_path):
    base_real = os.path.realpath(base_dir)
    target_real = os.path.realpath(target_path)
    return target_real == base_real or target_real.startswith(base_real + os.sep)


def scan_mods_manifest(mods_dir=None, room_code="", game_version=""):
    """扫描 Mods 目录生成 ModManifest（跳过 SimSync 自身文件与暂存区）。"""
    base = mods_dir or MODS_DIR
    entries = []
    if os.path.isdir(base):
        load_order = 0
        for root, dirs, files in os.walk(base):
            # 跳过暂存区、缓存目录及隐藏目录
            dirs[:] = sorted(
                d for d in dirs
                if d not in ("SimSync_Stage", "__pycache__") and not d.startswith(".")
            )
            for fn in sorted(files):
                low = fn.lower()
                if not low.endswith(MOD_ALLOWED_SUFFIXES):
                    continue
                if fn == "Sims4Multiplayer.ts4script" or fn.startswith("mp_"):
                    continue
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, base).replace("\\", "/")
                safe_rel = _safe_mod_rel_path(rel)
                if not safe_rel:
                    continue
                try:
                    size = int(os.path.getsize(full))
                    sha = hash_mod_file(full, sample_limit=MOD_FULL_HASH_LIMIT)
                except OSError:
                    continue
                load_order += 1
                entries.append(ModEntry(
                    rel_path=safe_rel,
                    size=size,
                    sha256=sha,
                    load_order=load_order,
                ))
    mf = ModManifest(
        room_code=room_code or "",
        game_version=game_version or "",
        entries=entries,
        created_ts=time.time(),
    )
    return mf


def refresh_host_manifest(mods_dir=None, room_code="", game_version=""):
    """刷新并缓存房主 manifest。"""
    global _host_manifest
    mf = scan_mods_manifest(mods_dir=mods_dir, room_code=room_code, game_version=game_version)
    with _lock:
        _host_manifest = mf
    _log("mod_sync: scanned {} mods, hash={}".format(
        len(mf.entries), mf.manifest_hash()[:8]))
    return mf


def refresh_host_manifest_async(mods_dir=None, room_code="", game_version=""):
    """后台线程扫描房主 Mods 目录（不阻塞启动器/游戏主线程）。"""
    def _worker():
        try:
            refresh_host_manifest(mods_dir=mods_dir, room_code=room_code, game_version=game_version)
        except Exception as e:
            _log("mod_sync async scan error: {}".format(e))
    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    return t


def get_host_manifest_hash():
    """获取房主 manifest 指纹前 8 位（未扫描返回空串）。"""
    with _lock:
        if _host_manifest is None:
            return ""
        return _host_manifest.manifest_hash()[:8]


def _send_to_pid_or_client(sock, payload):
    if network is None:
        return False
    return network._send_json(sock, payload)


def request_manifest():
    """客机请求房主 Mod manifest。"""
    if network is None or network._is_host or network._client_socket is None:
        return False
    return network._send_json(network._client_socket, {"type": "mods_manifest_req"}, prio=0)


def request_mod_chunks(rel_path):
    """客机请求房主分发指定 mod 文件。"""
    safe = _safe_mod_rel_path(rel_path)
    if not safe or network is None or network._is_host or network._client_socket is None:
        return False
    return network._send_json(network._client_socket, {
        "type": "mods_chunk_req",
        "rel_path": safe,
    }, prio=0)


def send_mod_file_to_pid(sender_pid, rel_path, mods_dir=None):
    """房主流式分块发送单个 mod 文件给指定客机（在后台或测试中调用）。"""
    safe = _safe_mod_rel_path(rel_path)
    if not safe or network is None or not network._is_host:
        return False, "invalid_request"
    base = mods_dir or MODS_DIR
    full = os.path.join(base, *safe.split("/"))
    if not _is_within_dir(base, full) or not os.path.isfile(full):
        return False, "file_not_found"
    with network._clients_lock:
        entry = network._clients.get(sender_pid)
        sock = entry[0] if entry else None
    if sock is None:
        return False, "client_not_connected"

    try:
        total_bytes = int(os.path.getsize(full))
        raw_chunk_bytes = 48 * 1024  # 3 的倍数，base64 后约 64KB
        total_chunks = max(1, (total_bytes + raw_chunk_bytes - 1) // raw_chunk_bytes)
        sha = hashlib.sha256()
        with open(full, "rb") as f:
            if total_bytes == 0:
                _send_to_pid_or_client(sock, {
                    "type": "mods_chunk",
                    "rel_path": safe,
                    "index": 0,
                    "total": 1,
                    "total_bytes": 0,
                    "data": "",
                })
            else:
                for i in range(total_chunks):
                    raw = f.read(raw_chunk_bytes)
                    if not raw:
                        break
                    sha.update(raw)
                    _send_to_pid_or_client(sock, {
                        "type": "mods_chunk",
                        "rel_path": safe,
                        "index": i,
                        "total": total_chunks,
                        "total_bytes": total_bytes,
                        "data": base64.b64encode(raw).decode("ascii"),
                    })
        digest = sha.hexdigest()
        _send_to_pid_or_client(sock, {
            "type": "mods_chunk_done",
            "rel_path": safe,
            "total_bytes": total_bytes,
            "sha256": digest,
        })
        _log("mod_sync: sent {} ({}B, {} chunks) to pid={}".format(
            safe, total_bytes, total_chunks, sender_pid))
        return True, digest
    except Exception as e:
        _log("mod_sync send error: {}".format(e))
        return False, str(e)


def _try_finalize_mod(safe_rel, expected_sha="", total_bytes=0, stage_dir=None):
    cache = _recv_mod_cache.get(safe_rel)
    if not cache or cache.get("completed"):
        return False
    total = int(cache.get("total", 0) or 0)
    chunks = cache.get("chunks", {})
    if total <= 0 or len(chunks) < total:
        return False
    if sorted(chunks.keys()) != list(range(total)):
        return False

    raw = b"".join(base64.b64decode(chunks[i]) for i in range(total))
    actual_sha = hashlib.sha256(raw).hexdigest()
    if expected_sha and actual_sha != expected_sha:
        _log("mod_sync: SHA mismatch for {}: {} != {}".format(
            safe_rel, actual_sha[:12], expected_sha[:12]))
        _notify("Mod 校验失败 ({})，请重新下载".format(safe_rel))
        _recv_mod_cache.pop(safe_rel, None)
        return False

    stage_base = stage_dir or STAGE_DIR
    dest = os.path.join(stage_base, *safe_rel.split("/"))
    if not _is_within_dir(stage_base, dest):
        _recv_mod_cache.pop(safe_rel, None)
        return False
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".tmp"
    with open(tmp, "wb") as f:
        f.write(raw)
    os.replace(tmp, dest)

    cache["completed"] = True
    _recv_mod_cache.pop(safe_rel, None)
    _mod_progress[safe_rel] = ModSyncProgress(
        rel_path=safe_rel,
        received_bytes=len(raw),
        total_bytes=total_bytes or len(raw),
        received_chunks=total,
        total_chunks=total,
        sha256=actual_sha,
        staged_path=dest,
    )
    if safe_rel.lower().endswith((".ts4script", ".py")):
        _notify("Mod 已暂存: {}（脚本 Mod 需确认应用并重启游戏生效）".format(safe_rel))
    else:
        _notify("Mod 已暂存: {}（请在启动器确认应用到 Mods）".format(safe_rel))
    _log("mod_sync: staged {} ({}B)".format(dest, len(raw)))
    return True


def apply_staged_mods(stage_dir=None, mods_dir=None):
    """将暂存区 Mods/SimSync_Stage/ 下已验证的 mod 移动到 Mods/ 目录（启动器游戏未运行时调用）。"""
    src_base = stage_dir or STAGE_DIR
    dst_base = mods_dir or MODS_DIR
    moved = []
    errors = []
    if not os.path.isdir(src_base):
        return 0, []
    for root, dirs, files in os.walk(src_base):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for fn in sorted(files):
            if fn.endswith(".tmp"):
                continue
            src = os.path.join(root, fn)
            rel = os.path.relpath(src, src_base).replace("\\", "/")
            safe = _safe_mod_rel_path(rel)
            if not safe:
                continue
            dst = os.path.join(dst_base, *safe.split("/"))
            if not _is_within_dir(dst_base, dst):
                continue
            try:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                if os.path.exists(dst):
                    os.replace(dst, dst + ".bak")
                os.replace(src, dst)
                moved.append(safe)
            except Exception as e:
                errors.append("{}: {}".format(safe, e))
    return len(moved), errors


def process_message(data, sender_pid=None, mods_dir=None, stage_dir=None):
    """处理 mod_sync 协议消息。"""
    global _remote_host_manifest, _last_diff, _mods_synced
    mtype = data.get("type")
    try:
        if mtype == "mods_manifest_req":
            if not network or not network._is_host or sender_pid is None:
                return
            with _lock:
                mf = _host_manifest
            if mf is None:
                mf = refresh_host_manifest(mods_dir=mods_dir)
            with network._clients_lock:
                entry = network._clients.get(sender_pid)
                sock = entry[0] if entry else None
            if sock is not None:
                network._send_json(sock, {
                    "type": "mods_manifest",
                    "manifest": mf.to_dict(),
                }, prio=1)
            return

        if mtype == "mods_manifest":
            if network and network._is_host:
                return
            mf_dict = data.get("manifest") or data
            host_mf = ModManifest.from_dict(mf_dict)
            _remote_host_manifest = host_mf
            mine = scan_mods_manifest(mods_dir=mods_dir, room_code=host_mf.room_code)
            diff = ModDiff.compute(host_mf, mine)
            _last_diff = diff
            _mods_synced = diff.is_empty()
            if network and network._client_socket is not None:
                network._send_json(network._client_socket, {
                    "type": "mods_mismatch",
                    "missing": diff.missing,
                    "extra": diff.extra,
                    "different": diff.different,
                    "manifest_hash": mine.manifest_hash(),
                }, prio=1)
            if not diff.is_empty():
                _notify("Mod 不一致：缺 {} 个，多 {} 个，版本不同 {} 个".format(
                    len(diff.missing), len(diff.extra), len(diff.different)))
            else:
                _notify("Mod 指纹校验通过 ✅")
            return

        if mtype == "mods_mismatch":
            if not network or not network._is_host or sender_pid is None:
                return
            diff = ModDiff.from_dict(data)
            is_ok = diff.is_empty()
            try:
                from multimod import lobby
                lobby.on_member_mods_status(sender_pid, is_ok, diff.to_dict())
            except Exception as e:
                _log("mod_sync update lobby err: {}".format(e))
            return

        if mtype == "mods_chunk_req":
            if not network or not network._is_host or sender_pid is None:
                return
            rel_path = data.get("rel_path", "")
            send_mod_file_to_pid(sender_pid, rel_path, mods_dir=mods_dir)
            return

        if mtype == "mods_chunk":
            if network and network._is_host:
                return
            safe = _safe_mod_rel_path(data.get("rel_path", ""))
            if not safe:
                return
            try:
                index = int(data.get("index", -1))
                total = int(data.get("total", 0))
                total_bytes = int(data.get("total_bytes", 0) or 0)
            except (TypeError, ValueError):
                return
            chunk = data.get("data", "")
            if total <= 0 or total > _MAX_MOD_CHUNKS or index < 0 or index >= total:
                return
            if not isinstance(chunk, str) or len(chunk) > MOD_CHUNK_SIZE * 2:
                return
            while len(_recv_mod_cache) >= _MAX_RECV_MODS and safe not in _recv_mod_cache:
                oldest = next(iter(_recv_mod_cache))
                _recv_mod_cache.pop(oldest, None)
            cache = _recv_mod_cache.setdefault(safe, {
                "chunks": {},
                "total": total,
                "total_bytes": total_bytes,
                "sha256": str(data.get("sha256", "")),
                "completed": False,
            })
            cache["chunks"][index] = chunk
            cache["total"] = total
            if data.get("sha256"):
                cache["sha256"] = str(data["sha256"])
            _mod_progress[safe] = ModSyncProgress(
                rel_path=safe,
                received_bytes=len(cache["chunks"]) * (total_bytes // max(1, total)),
                total_bytes=total_bytes,
                received_chunks=len(cache["chunks"]),
                total_chunks=total,
                sha256=cache.get("sha256", ""),
            )
            if cache.get("sha256") and len(cache["chunks"]) >= total:
                _try_finalize_mod(
                    safe,
                    expected_sha=cache["sha256"],
                    total_bytes=total_bytes,
                    stage_dir=stage_dir,
                )
            return

        if mtype == "mods_chunk_done":
            if network and network._is_host:
                return
            safe = _safe_mod_rel_path(data.get("rel_path", ""))
            if not safe:
                return
            sha = str(data.get("sha256", ""))
            total_bytes = int(data.get("total_bytes", 0) or 0)
            _try_finalize_mod(safe, expected_sha=sha, total_bytes=total_bytes, stage_dir=stage_dir)
            return

        if mtype == "mods_sync_done":
            if network and network._is_host:
                return
            _mods_synced = True
            _notify("全员 Mod 一致性校验完成 ✅")
            return
    except Exception as e:
        _log("mod_sync process error: {}".format(e))


def reset_state():
    global _host_manifest, _remote_host_manifest, _last_diff, _mods_synced
    with _lock:
        _host_manifest = None
        _remote_host_manifest = None
        _last_diff = None
        _mods_synced = False
        _recv_mod_cache.clear()
        _mod_progress.clear()
