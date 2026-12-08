"""批量测试入口：直接读取 .jsonl 测试集，自动将原记录全部字段透传写入 chat_output_traces.jsonl。

用法：改下面配置区，然后直接运行 python chat_multi.py
"""
import asyncio
from collections import Counter
import importlib
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import chat_single
from nanobot.providers.api_logger import install_api_logger

# ===== 改这里 =====
FRAMEWORK = "v1"                  # 一键切换框架："v1"=当前 v1.5；"origin"=存档原版 v1；"v2"=实验版 uav_workspace2
WORKSPACES = {
    "v1": Path("/data01/whyu11/uav_workspace"),
    "origin": Path("/data01/whyu11/uav_workspace_origin"),
    "v2": Path("/data01/whyu11/uav_workspace2"),
}
INPUT_FILES = [
    "/data01/whyu11/uav_workspace/queries/任务大脑训前data_2500_1126.jsonl",
    "/data01/whyu11/uav_workspace/queries/multi_uav_3_4_5_240_v4_20261204.jsonl",
]
LIMIT = None                        # 本次待跑条目上限（例如先测前 5 条）；设为 None 跑全部待跑
CONCURRENCY = 20                  # 同时跑几条会话（全量批测可调大如 20）
CLEAR_OUTPUT_BEFORE_RUN = False   # True=运行前清空当前框架旧的 traces/output；False=追加写入
RESUME = True                     # True=自动跳过当前框架 traces 中已测完的条目（支持随时中断、加新文件接着测）；False=全量重跑
AUTO_CONVERT_TO_SFT = False       # True=跑批完毕后自动保留原轨迹并转换为纯净 SFT JSONL
# ==================


def resolve_framework_paths():
    """根据 FRAMEWORK 返回 (workspace, output_path, traces_path, api_log_path)，隔离 v1/v2 产出。"""
    if FRAMEWORK not in WORKSPACES:
        raise ValueError(f"未知 FRAMEWORK={FRAMEWORK!r}，可选: {sorted(WORKSPACES)}")
    ws = WORKSPACES[FRAMEWORK].expanduser().resolve()
    if not ws.is_dir():
        raise FileNotFoundError(f"工作区不存在: {ws}")
    if FRAMEWORK == "v1":
        return ws, chat_single.OUTPUT_PATH, chat_single.TRACES_PATH, chat_single.API_LOG_PATH
    base = Path(__file__).resolve().parent
    return (
        ws,
        base / f"chat_output_{FRAMEWORK}.jsonl",
        base / f"chat_output_traces_{FRAMEWORK}.jsonl",
        base / f"chat_api_calls_{FRAMEWORK}.jsonl",
    )


def load_items(src: Path, limit=None):
    """读取 .jsonl 测试集，返回 [(q, extra_meta), ...]。"""
    items = []
    for line_no, raw_line in enumerate(src.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        obj = json.loads(line)
        if not isinstance(obj, dict):
            raise ValueError(f"{src.name} 第 {line_no} 行不是 JSON 对象")
        q = (obj.get("q") or obj.get("query") or "").strip()
        if not q:
            raise ValueError(f"{src.name} 第 {line_no} 行缺少 q/query 字段")
        extra_meta = {k: v for k, v in obj.items() if k not in ("q", "query", "input")}
        items.append((q, extra_meta))
        if limit is not None and len(items) >= limit:
            break
    return items


async def run_one(sem, i, total, q, extra_meta, workspace, output_path, traces_path, api_log_path):
    async with sem:
        session_key = f"{time.strftime('%m%d-%H%M%S')}-{FRAMEWORK}-batch-{i:03d}-{q[:15]}"
        print(f"\n{'=' * 20} [{FRAMEWORK} {i}/{total}] {q[:40]} {'=' * 20}", file=sys.stderr)
        try:
            await chat_single.main(
                q,
                session_key,
                install_logger=False,
                extra_meta=extra_meta,
                workspace=workspace,
                output_path=output_path,
                traces_path=traces_path,
                api_log_path=api_log_path,
            )
            return True
        except Exception as e:
            # 单条失败不中断整批；失败也写进对应 output（保留原元数据字段）
            print(f"[batch] 第 {i} 条失败: {e}", file=sys.stderr)
            q_id = extra_meta.get("q_id") or extra_meta.get("case_id") or session_key
            record = {
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                "q_id": q_id,
                "session_key": session_key,
                "model": chat_single.MODEL_OVERRIDE or "",
                **extra_meta,
                "query": q,
                "think": None,
                "output": None,
                "skills_used": [],
                "error": str(e),
            }
            with open(output_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
            return False


def load_completed_queries(traces_path: Path) -> tuple[Counter, int]:
    """读取已完成且有效回复的轨迹计数，容忍中断造成的末尾半行损坏。"""
    counts: Counter = Counter()
    corrupt = 0
    if not traces_path.exists():
        return counts, corrupt
    with traces_path.open("r", encoding="utf-8", errors="replace") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                corrupt += 1
                continue
            if not isinstance(obj, dict):
                continue
            q = (obj.get("q") or obj.get("query") or "").strip()
            reply = obj.get("reply")
            if q and isinstance(reply, str) and reply.strip() and not reply.lstrip().startswith("Error:"):
                counts[q] += 1
    return counts, corrupt


def load_all_items(input_files, limit=None):
    """按次序读取多个 .jsonl 文件，返回 [(文件名, [(q, extra_meta), ...]), ...]。"""
    files = [input_files] if isinstance(input_files, (str, Path)) else list(input_files)
    file_batches = []
    loaded = 0
    for raw_path in files:
        src = Path(raw_path)
        if not src.is_absolute():
            src = Path(__file__).with_name(str(raw_path))
        remaining = None if limit is None else max(0, limit - loaded)
        if remaining == 0:
            break
        part = load_items(src, limit=remaining)
        file_batches.append((src.name, part))
        loaded += len(part)
    return file_batches


def select_pending(file_batches, done_counts: Counter, limit=None):
    """按输入顺序扣除已测完条数，返回 (pending, stats[(name, total, skipped, todo)], total_skipped)。"""
    rem = Counter(done_counts)
    pending, stats = [], []
    total_skipped = 0
    for name, part in file_batches:
        file_todo = []
        skipped = 0
        for item in part:
            q = item[0]
            if rem[q] > 0:
                rem[q] -= 1
                skipped += 1
            else:
                file_todo.append(item)
        total_skipped += skipped
        stats.append((name, len(part), skipped, len(file_todo)))
        pending.extend(file_todo)
    if limit is not None:
        pending = pending[:limit]
    return pending, stats, total_skipped


async def main():
    workspace, output_path, traces_path, api_log_path = resolve_framework_paths()
    print(f"[batch] 当前框架: {FRAMEWORK} -> {workspace} | traces={traces_path.name}", file=sys.stderr)

    if CLEAR_OUTPUT_BEFORE_RUN:
        for p in (output_path, traces_path):
            if p.exists():
                p.unlink()
        print(f"[batch] 已清空 {FRAMEWORK} 旧的输出文件", file=sys.stderr)

    file_batches = load_all_items(INPUT_FILES)
    if RESUME and not CLEAR_OUTPUT_BEFORE_RUN:
        done_counts, corrupt = load_completed_queries(traces_path)
        if corrupt:
            print(f"[batch] 警告: 轨迹文件存在 {corrupt} 行残缺记录（可能上次中断写入半行），已自动忽略", file=sys.stderr)
    else:
        done_counts = Counter()

    pending, stats, total_skipped = select_pending(file_batches, done_counts, limit=LIMIT)
    detail = " + ".join(f"{name}(已完{sk}/待跑{td})" for name, _, sk, td in stats)
    print(
        f"[batch] {detail} => 本次待跑 {len(pending)} 条（跳过已完 {total_skipped} 条，LIMIT={LIMIT}），并发 {CONCURRENCY}",
        file=sys.stderr,
    )
    if not pending:
        print("[batch] 所有条目均已完成，无需运行", file=sys.stderr)
        return

    install_api_logger(str(api_log_path), mode="a")
    sem = asyncio.Semaphore(max(1, CONCURRENCY))
    results = await asyncio.gather(
        *(
            run_one(sem, i, len(pending), q, meta, workspace, output_path, traces_path, api_log_path)
            for i, (q, meta) in enumerate(pending, 1)
        )
    )
    print(f"\n[batch] 全部完成: 成功 {sum(results)} 条，失败 {len(results) - sum(results)} 条", file=sys.stderr)

    if AUTO_CONVERT_TO_SFT and traces_path.exists():
        conv_dir = str(Path(__file__).resolve().parent / "转换")
        if conv_dir not in sys.path:
            sys.path.insert(0, conv_dir)
        try:
            conv_mod = importlib.import_module("convert_traces_to_sft")
            sft_out = conv_mod.DEFAULT_OUTPUT_DIR / f"{traces_path.stem}_sft.jsonl"
            tpl = api_log_path if api_log_path.exists() else None
            count, _ = conv_mod.convert_file(traces_path, sft_out, template_path=tpl)
            print(f"[batch] 自动转换完成（{count} 条）: SFT -> {sft_out}", file=sys.stderr)
        except Exception as e:
            print(f"[batch] 自动转换失败（原始轨迹已保留）: {e}", file=sys.stderr)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[batch] 已手动中断；已完成条目已实时落盘，直接重跑即可继续未完成及新增文件。", file=sys.stderr)
        raise SystemExit(130)
