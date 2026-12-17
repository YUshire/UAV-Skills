#!/usr/bin/env python3
"""1216 专用续跑入口。--check 仅读账本，不请求模型。"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
from pathlib import Path
import shutil
import sys
import time

import run_reward_scoring as rm

ROOT = Path(__file__).resolve().parent
BATCH = ROOT / "data/1216测试"
WORK = ROOT / "data/rm_ab_1216"
FILES = [BATCH / f"chat_output_traces_{part}_{model}_sft.jsonl"
         for model in ("qwen38_27b", "deepseek_v4_flash_0731")
         for part in ("test150", "new150", "q100", "test74")]
OLD = "a17d2286a4b4daf1a240990ebb4572f6810fda00e38af7612ac5de373133996c"
NEW = "c54c58e8890544590ba5f161b22dd45b35df5197f5229547101e891cbd365c46"


def active_scorers():
    """原打分进程不认识新锁，包括挂起的进程也须拒绝。"""
    for process in Path("/proc").glob("[0-9]*"):
        try:
            cmd = (process / "cmdline").read_bytes().decode(errors="replace").split("\0")
        except OSError:
            continue
        if (any(Path(x).name == "run_reward_scoring.py" for x in cmd)
                and any(BATCH.name in x for x in cmd)):
            yield process.name


def inspect_batch(files):
    jobs = []
    total = reused = 0
    for source in files:
        ledger, merged = rm.resolve_batch_outputs(source)
        by_session = rm.load_scores(ledger)[0] if ledger.exists() else {}
        seen = set()
        skip = 0
        for _, record in rm.read_records(source):
            key = rm.score_session_key(record)
            if not key or key in seen:
                raise ValueError(f"{source.name} 的 session_key 缺失或重复")
            seen.add(key)
            old = by_session.get(key)
            if old is not None:
                if old.get("_rm_record_hash") != rm.score_record_hash(record):
                    raise ValueError(f"{source.name} 轨迹已变化，停止以保护旧账本")
                if not old.get("_rm_error") and old.get("final_score") is not None and rm.normalize_and_validate_score(old):
                    skip += 1
        if set(by_session) - seen:
            raise ValueError(f"{ledger.name} 包含不匹配的旧会话")
        count = len(seen)
        total += count
        reused += skip
        if skip < count or not merged.exists():
            jobs.append(source)
        print(f"{source.name}  复用 {skip}/{count}，待打 {count - skip}")
    print(f"总计 {total}，复用 {reused}，待打 {total - reused}", flush=True)
    return jobs, total, reused


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_inputs():
    for row in (WORK / "inputs.sha256").read_text().splitlines():
        expected, name = row.split("  ", 1)
        if digest(ROOT / name) != expected:
            raise SystemExit(f"{name} 已改变，停止以免续跑混用输入或规则。")


def activate():
    """仅首轮切换时用到。旧进程结束后才原子替换，保留原文件，绝不覆盖并发编辑。"""
    primary = ROOT / "run_reward_scoring.py"
    staged = WORK / "stage" / primary.name
    if digest(primary) == NEW:
        return
    if digest(primary) != OLD or digest(staged) != NEW:
        raise SystemExit("脚本与已测试版本不符，已停止。未覆盖现有文件。")
    backup = WORK / "before_1216.py.bak"
    if not backup.exists():
        shutil.copy2(primary, backup)
    if digest(backup) != OLD or digest(primary) != OLD or list(active_scorers()):
        raise SystemExit("备份校验失败、主脚本变化或存在其他打分进程，未切换。")
    staged.replace(primary)
    print("已切换到通过离线回放的版本，采样和输入保持原值。", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="只读核对断点")
    args = parser.parse_args()
    active = list(active_scorers())
    if active:
        print("原进程仍在运行或挂起，PID " + ",".join(active), flush=True)
        if not args.check:
            raise SystemExit("为防止双写，本次未启动。请在原进程退出后使用此入口。")
    if args.check:
        verify_inputs()
        inspect_batch(FILES)
        return

    lock = (WORK / "batch.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("已有续跑或切换任务在执行，未重复启动。")
    verify_inputs()
    jobs, total, _ = inspect_batch(FILES)
    if total != 948:
        raise SystemExit("输入数量与 948 不符，停止。")
    if not jobs:
        print("本轮已完成，无需重打。")
        return
    activate()
    backup = WORK / time.strftime("resume_%Y%m%d_%H%M%S")
    backup.mkdir()
    for source in jobs:
        for output in rm.resolve_batch_outputs(source):
            if output.exists():
                shutil.copy2(output, backup / output.name)
    # exec 后保留排他锁，重新加载切换后的代码，避免沿用旧模块。
    os.set_inheritable(lock.fileno(), True)
    os.execv(sys.executable, [sys.executable, "-u", str(ROOT / "run_reward_scoring.py"),
                              "--resume", "--pipeline-files", "--concurrency", "20",
                              "--temperature", "0.0", "--max-tokens", "12288",
                              "-i", *map(str, jobs)])


if __name__ == "__main__":
    main()
