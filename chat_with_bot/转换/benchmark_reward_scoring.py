#!/usr/bin/env python3
"""只读已有账本。默认仅预览分层抽样，--execute 在独立目录实测原参数、A、B。"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
from pathlib import Path
import random
import re
from statistics import mean
import time
import urllib.request

import run_reward_scoring as rm

ARMS = {
    "control": {},
    "A": {"retry_temperature": 0.4, "retry_cap": 16384},
    "B": {"thinking_temperature": 0.6, "thinking_top_p": 0.95},
}
NOTES = {None: "first", "bumped_max_tokens_to_20480": "bumped",
         "fallback_disable_thinking": "fallback"}


def dump(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False)


def read_batch(folder, expected_total=None):
    """用原始轨迹和 session + 内容指纹连接。允许预览部分账本，正式实验须全部写完。"""
    cases = []
    total = matched = 0
    for source in sorted(folder.glob("chat_output_traces_*_sft.jsonl")):
        ledger, merged = rm.resolve_batch_outputs(source)
        scores = rm.load_scores(ledger)[0] if ledger.is_file() else {}
        if expected_total and not merged.is_file():
            raise ValueError(f"未完成合并 {source.name}")
        for idx, (_, record) in enumerate(rm.read_records(source), 1):
            total += 1
            score = scores.get(rm.score_session_key(record))
            if score is None:
                continue
            if score.get("_rm_record_hash") != rm.score_record_hash(record):
                raise ValueError(f"轨迹内容已变动 {source.name} #{idx}")
            matched += 1
            kind = NOTES.get(score.get("_rm_note"))
            prompt_tokens = score.get("_rm_usage", {}).get("prompt_tokens")
            if (not kind or score.get("_rm_error") or score.get("final_score") is None
                    or not prompt_tokens or not rm.normalize_and_validate_score(score)):
                continue
            # 仅比较采样，排除可能触发 90K 上下文适配的记录。
            if prompt_tokens + 20480 + 128 > 90000:
                continue
            cases.append((dict(file=source.name, row=idx, model=record.get("model"), session_key=score["session_key"],
                               q_id=score["q_id"], kind=kind, prompt_tokens=prompt_tokens,
                               config=score.get("_rm_config_hash"), record_hash=score["_rm_record_hash"]),
                          record, score))
    if expected_total and (matched != expected_total or total != expected_total):
        raise ValueError(f"账本匹配 {matched}/{total}，预期 {expected_total}")
    return cases


def sample(cases, count, seed):
    if not 30 <= count <= 50 or len(cases) < count:
        raise ValueError("实验须有 30–50 条不同的已评分轨迹")
    groups = defaultdict(list)
    for case in cases:
        groups[case[0]["kind"]].append(case)
    if set(groups) != set(NOTES.values()):
        raise ValueError("缺少首轮成功、扩容成功或关闭思考样本")
    # 按历史路径比例分配，组内按分级、模型和长度排序后等距抽取。
    quotas = {k: max(1, round(count * len(v) / len(cases))) for k, v in groups.items()}
    while sum(quotas.values()) != count:
        sign = 1 if sum(quotas.values()) < count else -1
        k = max((k for k in groups if 1 <= quotas[k] + sign <= len(groups[k])),
                key=lambda k: sign * (count * len(groups[k]) / len(cases) - quotas[k]))
        quotas[k] += sign
    rng = random.Random(seed)
    selected = []
    for k, rows in sorted(groups.items()):
        rng.shuffle(rows)
        rows.sort(key=lambda x: (x[2]["decision"], x[1].get("model", ""), x[0]["prompt_tokens"] >= 30000))
        step = len(rows) / quotas[k]
        selected.extend(rows[int((i + 0.5) * step)] for i in range(quotas[k]))
    if not any(s["decision"] == "REJECT" for _, _, s in selected):
        raise ValueError("抽样缺少低分拒绝样本，停止实验")
    if len({m["record_hash"] for m, _, _ in selected}) != count:
        raise ValueError("抽样存在重复轨迹")
    return sorted(selected, key=lambda x: -x[0]["prompt_tokens"])


def idle(metrics):
    loads = defaultdict(list)
    for line in metrics.splitlines():
        match = re.match(r"vllm:num_requests_(running|waiting)\{[^}]+\}\s+(\S+)", line)
        if match:
            loads[match[1]].append(float(match[2]))
    return all(loads[k] and all(x == 0 for x in loads[k]) for k in ("running", "waiting"))


def wait_idle():
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = rm.API_BASE.removesuffix("/v1") + "/metrics"
    streak = 0
    deadline = time.monotonic() + 4 * 3600
    while time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=8) as response:
                free = idle(response.read().decode())
        except (OSError, ValueError):
            free = False
        streak = streak + 1 if free else 0
        if streak >= 3:
            return
        time.sleep(15 if free else 60)
    raise TimeoutError("未确认服务空闲，停止实验")


def grade(index, total, case, arm, template):
    meta, record, _ = case
    args = argparse.Namespace(api_base=rm.API_BASE, model=rm.MODEL, api_key=rm.API_KEY,
                              max_tokens=12288, timeout=rm.TIMEOUT, temperature=0.0,
                              disable_thinking=False, input_field="input", use_cached_input=False)
    attempts = []
    _, _, _, score, error, elapsed = rm.score_one(
        index + 1, total, record, args, template, attempts=attempts, **ARMS[arm])
    return dict(index=index, score=score, attempts=attempts, seconds=round(elapsed, 3),
                failed=bool(error) or score is None)


def compare(reference, rows):
    pairs = [(ref, row["score"]) for ref, row in zip(reference, rows, strict=True)
             if ref and not row["failed"]]
    if not pairs:
        return {"paired": 0, "identical": False}
    delta = [b["final_score"] - a["final_score"] for a, b in pairs]
    same_decision = sum(a["decision"] == b["decision"] for a, b in pairs)
    same_critical = sum(set(a["critical_violations"]) == set(b["critical_violations"]) for a, b in pairs)
    same_dims = sum(rm.compute_composite_score(a)["scores"] == rm.compute_composite_score(b)["scores"]
                    for a, b in pairs)
    n = len(pairs)
    return dict(paired=n, mean_delta=round(mean(delta), 4), mae=round(mean(map(abs, delta)), 4),
                max_delta=max(map(abs, delta)), decision_agreement=same_decision / n,
                critical_agreement=same_critical / n, dimensions_agreement=same_dims / n,
                identical=n == len(rows) == same_decision == same_critical == same_dims and not any(delta))


def metrics(rows):
    attempts = [a for r in rows for a in r["attempts"]]
    clipped = [a for a in attempts if a.get("finish_reason") == "length"]
    repeat = [a["reasoning_tail_repeat"] for a in clipped if a.get("reasoning_tail_repeat") is not None]
    return dict(n=len(rows), failures=sum(r["failed"] for r in rows),
                first_length_rate=mean(bool(r["attempts"]) and r["attempts"][0].get("finish_reason") == "length"
                                       for r in rows),
                retry_rate=mean(len(r["attempts"]) > 1 for r in rows),
                fallback_rate=mean(any(not a["thinking"] for a in r["attempts"]) for r in rows),
                request_seconds=round(sum(r["seconds"] for r in rows), 3),
                known_completion_tokens=sum(a.get("completion_tokens") or 0 for a in attempts),
                length_count=len(clipped), measurable_tails=len(repeat),
                highly_repeated_tails=sum(f >= 0.5 for f in repeat),
                transport_errors=sum(a.get("error") not in (None, "parse", "context_length") for a in attempts),
                context_errors=sum(a.get("error") == "context_length" for a in attempts))


def run(cases, out, concurrency):
    template = rm.load_prompt_template(rm.DEFAULT_PROMPT)
    historical = [s for _, _, s in cases]
    report = {}
    control = []
    for arm in ARMS:
        print(f"{arm} 等待服务连续空闲", flush=True)
        wait_idle()
        print(f"{arm} 开始", flush=True)
        start = time.monotonic()
        rows = []
        with (out / f"{arm}.jsonl").open("x", encoding="utf-8") as stream:
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                pending = [pool.submit(grade, i, len(cases), case, arm, template) for i, case in enumerate(cases)]
                for future in as_completed(pending):
                    result = future.result()
                    rows.append(result)
                    print(dump(result), file=stream, flush=True)
        elapsed = round(time.monotonic() - start, 3)
        rows.sort(key=lambda r: r["index"])
        if arm == "control":
            control = [r["score"] for r in rows]
        summary = dict(**metrics(rows), wall_seconds=elapsed, vs_history=compare(historical, rows))
        summary["by_history"] = {kind: metrics([r for r in rows if cases[r["index"]][0]["kind"] == kind])
                                 for kind in NOTES.values()}
        summary["changes"] = [
            dict(index=r["index"], q_id=meta.get("q_id"), file=meta.get("file"),
                 delta=round(r["score"]["final_score"] - old["final_score"], 4),
                 before=old["decision"], after=r["score"]["decision"])
            for (meta, _, old), r in zip(cases, rows, strict=True)
            if not r["failed"] and not compare([old], [r])["identical"]
        ]
        long_rows = [r for r in rows if cases[r["index"]][0]["prompt_tokens"] >= 30000]
        summary["long"] = metrics(long_rows) if long_rows else None
        if arm != "control":
            base = report["control"]
            summary["vs_control"] = compare(control, rows)
            summary["wall_reduction"] = round(1 - elapsed / base["wall_seconds"], 4)
            summary["sampling_applied"] = sum(
                any(a["thinking"] and a["temperature"] == (0.4 if arm == "A" else 0.6)
                    for a in row["attempts"]) for row in rows)
            summary["eligible_for_review"] = (
                summary["vs_history"]["identical"] and summary["vs_control"]["identical"]
                and summary["sampling_applied"] > 0 and not summary["transport_errors"] and not base["transport_errors"]
                and not base["context_errors"] and not summary["context_errors"]
                and summary["fallback_rate"] <= base["fallback_rate"]
                and summary["wall_reduction"] > 0 and summary["request_seconds"] < base["request_seconds"])
        report[arm] = summary
        tmp = out / "report.tmp"
        tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(out / "report.json")
        print(arm, dump(summary), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--expect-total", type=int)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--count", type=int, default=40, choices=range(30, 51))
    parser.add_argument("--concurrency", type=int, default=12, choices=range(1, 21))
    parser.add_argument("--seed", type=int, default=1216)
    args = parser.parse_args()
    if args.execute and (not args.out or not args.expect_total or args.expect_total < args.count):
        parser.error("--execute 需指定新的 --out 目录和 --expect-total")
    cases = sample(read_batch(args.batch, args.expect_total), args.count, args.seed)
    print("分层", Counter(m["kind"] for m, _, _ in cases), Counter(s["decision"] for _, _, s in cases),
          "长输入", sum(m["prompt_tokens"] >= 30000 for m, _, _ in cases), flush=True)
    if args.out:
        args.out.mkdir(parents=True, exist_ok=False)
        manifest = dict(model=rm.MODEL, arms=ARMS, concurrency=args.concurrency, seed=args.seed,
                        prompt_sha256=hashlib.sha256(rm.DEFAULT_PROMPT.read_bytes()).hexdigest(),
                        scorer_sha256=hashlib.sha256(Path(rm.__file__).read_bytes()).hexdigest(),
                        samples=[dict(**m, historical=s) for m, _, s in cases])
        (args.out / "sample.json").write_text(dump(manifest) + "\n", encoding="utf-8")
    if args.execute:
        run(cases, args.out, args.concurrency)


if __name__ == "__main__":
    main()
