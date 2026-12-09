#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分析 warmup_cache_diag.sh 产物：wired 常驻内存随累计生成 token 的填充速率是否趋平。

纯 stdlib；只读输入文件，不改写任何产物。

用法：
    python3 tools/analyze_warmup_diag.py --root <warmup_diag_目录> \
        [--segment-tokens 20000] [--plateau-kib-per-tok 5] [--plateau-segments 3] \
        [--out-json <路径>]

判据：
    每段（默认 20k 生成 token）计算 KiB/token = Δwired / Δtoken；
    连续 N 段（默认 3）均 < 阈值（默认 5 KiB/token）→ plateau（趋平，warmup 可行）；
    全程稳定在高位 → linear（线性无饱和，加长 warmup 无意义）；
    逐段明显下降但未到阈值 → decaying（衰减中，需继续延长观察）。
    若压缩器/swap 明显增长或 available 过低 → measurement_valid=false（数据被内存压力污染）。
"""
from __future__ import annotations

import argparse
import bisect
import json
import statistics
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

GIB = 1024.0 * 1024.0


def _finite(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if not path.exists():
        return rows
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def to_epoch(ts: Any) -> Optional[float]:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        return datetime.fromisoformat(ts).timestamp()
    except ValueError:
        return None


def load_requests(root: Path) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for p in sorted((root / "bench").glob("stage_*_requests.jsonl")):
        for r in read_jsonl(p):
            start = to_epoch(r.get("request_start_time"))
            end = to_epoch(r.get("response_end_time"))
            if end is None and start is not None and _finite(r.get("e2e_s")):
                end = start + float(r["e2e_s"])
            out.append({
                "sample_id": r.get("sample_id"),
                "start": start,
                "end": end,
                "completion_tokens": float(r["completion_tokens"]) if _finite(r.get("completion_tokens")) else 0.0,
                "prefill_tokens": float(r["prefill_tokens"]) if _finite(r.get("prefill_tokens")) else 0.0,
                "ttft_s": float(r["ttft_s"]) if _finite(r.get("ttft_s")) else None,
                "decode_tok_per_s": float(r["decode_tok_per_s"]) if _finite(r.get("decode_tok_per_s")) else None,
                "success": bool(r.get("success", True)),
                "error": r.get("error") or "",
            })
    out.sort(key=lambda x: (x["end"] if x["end"] is not None else float("inf")))
    return out


def load_workload(root: Path) -> List[Dict[str, Any]]:
    """回退数据源：bench 的 live counters（每完成一题写一行，含 completion_tokens 与 wall_time）。

    bench 被 watchdog SIGTERM 中止时可能不写 stage_*_requests.jsonl，此时用本文件分析。
    """
    out: List[Dict[str, Any]] = []
    for r in read_jsonl(root / "workload.jsonl"):
        t = r.get("wall_time")
        ct = float(r["completion_tokens"]) if _finite(r.get("completion_tokens")) else 0.0
        ds = float(r["decode_s"]) if _finite(r.get("decode_s")) else None
        out.append({
            "sample_id": f"{r.get('dataset_id')}:{r.get('record_index')}",
            "start": None,
            "end": float(t) if _finite(t) else None,
            "completion_tokens": ct,
            "prefill_tokens": float(r["prompt_tokens"]) if _finite(r.get("prompt_tokens")) else 0.0,
            "ttft_s": float(r["ttft_s"]) if _finite(r.get("ttft_s")) else None,
            "decode_tok_per_s": (ct / ds) if (ds and ds > 0) else None,
            "success": True,
            "error": "",
        })
    out.sort(key=lambda x: (x["end"] if x["end"] is not None else float("inf")))
    return out


def load_monitor(root: Path) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for r in read_jsonl(root / "monitor" / "metrics.jsonl"):
        t = r.get("wall_time")
        if not _finite(t):
            continue
        m = r.get("memory") or {}
        s = r.get("swap") or {}
        out.append({
            "t": float(t),
            "wired": float(m["wired_gib"]) if _finite(m.get("wired_gib")) else None,
            "avail": float(m["available_gib_approx"]) if _finite(m.get("available_gib_approx")) else None,
            "comp": float(m["compressor_occupied_gib"]) if _finite(m.get("compressor_occupied_gib")) else None,
            "used": float(m["used_gib_approx"]) if _finite(m.get("used_gib_approx")) else None,
            "swap": float(s["used_mib"]) if _finite(s.get("used_mib")) else None,
        })
    out.sort(key=lambda x: x["t"])
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, help="warmup_diag 输出目录（含 bench/ 与 monitor/）")
    ap.add_argument("--segment-tokens", type=int, default=20000)
    ap.add_argument("--plateau-kib-per-tok", type=float, default=5.0)
    ap.add_argument("--plateau-segments", type=int, default=3)
    ap.add_argument("--out-json", default=None)
    ap.add_argument("--requests-source", choices=("auto", "bench", "workload"), default="auto",
                    help="auto: 优先 bench/stage_*_requests.jsonl，缺失时回退 workload.jsonl")
    args = ap.parse_args()

    root = Path(args.root)
    reqs: List[Dict[str, Any]] = []
    src = ""
    if args.requests_source in ("auto", "bench"):
        reqs = load_requests(root)
        src = "bench/stage_*_requests.jsonl"
    if not reqs and args.requests_source in ("auto", "workload"):
        reqs = load_workload(root)
        src = "workload.jsonl"
    mon = load_monitor(root)
    if not reqs:
        print(f"[err] 未找到请求记录: {root}/bench/stage_*_requests.jsonl 与 workload.jsonl", file=sys.stderr)
        return 1
    if not mon:
        print(f"[err] 未找到监控采样: {root}/monitor/metrics.jsonl", file=sys.stderr)
        return 1

    # 累计 token 曲线（按请求结束时刻）
    ends: List[float] = []
    cums: List[float] = []
    total = 0.0
    for r in reqs:
        if r["end"] is None:
            continue
        total += r["completion_tokens"]
        ends.append(r["end"])
        cums.append(total)
    if not ends:
        print("[err] 请求缺少可用时间戳", file=sys.stderr)
        return 1

    def cum_at(t: float) -> float:
        i = bisect.bisect_right(ends, t)
        return cums[i - 1] if i > 0 else 0.0

    # 采样点上的 (cum, wired)
    pts: List[Tuple[float, float, Dict[str, Any]]] = []
    for s in mon:
        if s["wired"] is None:
            continue
        pts.append((cum_at(s["t"]), s["wired"], s))
    if len(pts) < 2:
        print("[err] 监控采样不足以分析", file=sys.stderr)
        return 1
    pc = [p[0] for p in pts]
    pw = [p[1] for p in pts]

    def wired_at(target: float) -> Tuple[float, str]:
        i = bisect.bisect_left(pc, target)
        if i <= 0:
            return pw[0], "clamped_low"
        if i >= len(pc):
            return pw[-1], "clamped_high"
        c0, c1 = pc[i - 1], pc[i]
        w0, w1 = pw[i - 1], pw[i]
        if c1 == c0:
            return w0, "exact"
        f = (target - c0) / (c1 - c0)
        return w0 + f * (w1 - w0), "interp"

    S = max(1, args.segment_tokens)
    n_seg = int(total // S)
    segs: List[Dict[str, Any]] = []
    for k in range(n_seg):
        lo, hi = k * S, (k + 1) * S
        w_lo, how_lo = wired_at(lo)
        w_hi, how_hi = wired_at(hi)
        inside = [p[2] for p in pts if lo <= p[0] < hi]
        segs.append({
            "index": k + 1,
            "tokens_from": lo,
            "tokens_to": hi,
            "wired_from": w_lo,
            "wired_to": w_hi,
            "delta_wired": w_hi - w_lo,
            "kib_per_tok": (w_hi - w_lo) * GIB / S,
            "interp": [how_lo, how_hi],
            "min_avail": min((s["avail"] for s in inside if s["avail"] is not None), default=None),
            "max_comp": max((s["comp"] for s in inside if s["comp"] is not None), default=None),
            "max_swap": max((s["swap"] for s in inside if s["swap"] is not None), default=None),
            "n_samples": len(inside),
        })

    tail_tokens = total - n_seg * S
    w_full_end, _ = wired_at(n_seg * S)
    w_last = pw[-1]

    # 总体
    first_tok_t = ends[0]
    mon_start = mon[0]["t"]
    cold_load_s = first_tok_t - mon_start
    # 起点取「首个请求完成」时刻：此前包含冷加载与首个请求自身的填充
    w_first_tok, _ = wired_at(cums[0])
    tokens_after_first = max(1.0, total - cums[0])
    overall_kib = (w_last - w_first_tok) * GIB / tokens_after_first

    vals = [s["kib_per_tok"] for s in segs]
    verdict = "insufficient"
    detail = ""
    if len(vals) >= max(3, args.plateau_segments):
        last_n = vals[-args.plateau_segments:]
        third = max(1, len(vals) // 3)
        first_third = statistics.mean(vals[:third])
        last_third = statistics.mean(vals[-third:])
        ratio = (last_third / first_third) if first_third else float("inf")
        if all(v < args.plateau_kib_per_tok for v in last_n):
            verdict = "plateau"
            detail = (f"末 {args.plateau_segments} 段均 < {args.plateau_kib_per_tok} KiB/token"
                      f"（{', '.join(f'{v:.1f}' for v in last_n)}）")
        elif ratio < 0.7:
            verdict = "decaying"
            detail = (f"后 1/3 段均值 {last_third:.1f} 相对前 1/3 段 {first_third:.1f} 下降 "
                      f"{(1 - ratio) * 100:.0f}%，但尚未低于阈值")
        else:
            verdict = "linear"
            detail = (f"各段稳定在 {min(vals):.1f}–{max(vals):.1f} KiB/token，"
                      f"后 1/3 段均值 {last_third:.1f} vs 前 1/3 段 {first_third:.1f}（比值 {ratio:.2f}）")
    else:
        detail = f"仅 {len(vals)} 段，不足以判定（需 ≥ {max(3, args.plateau_segments)} 段）"

    # 内存健康（数据是否被污染）
    comp_s = [s["comp"] for s in mon if s["comp"] is not None]
    swap_s = [s["swap"] for s in mon if s["swap"] is not None]
    avail_s = [s["avail"] for s in mon if s["avail"] is not None]
    comp_growth = (comp_s[-1] - comp_s[0]) if comp_s else 0.0
    swap_growth = (swap_s[-1] - swap_s[0]) if swap_s else 0.0
    min_avail = min(avail_s) if avail_s else None
    reasons: List[str] = []
    if comp_growth > 1.0:
        reasons.append(f"压缩器增长 {comp_growth:+.2f} GiB")
    if swap_growth > 512:
        reasons.append(f"swap 增长 {swap_growth:+.0f} MiB")
    if min_avail is not None and min_avail < 4.0:
        reasons.append(f"available 最低 {min_avail:.2f} GiB")
    measurement_valid = not reasons

    # bench 健康
    n_req = len(reqs)
    n_ok = sum(1 for r in reqs if r["success"])
    dec = [r["decode_tok_per_s"] for r in reqs if r["decode_tok_per_s"] is not None]
    ttft = [r["ttft_s"] for r in reqs if r["ttft_s"] is not None]

    # ---------------- 输出
    print(f"root: {root}  请求数据源: {src}")
    print(f"请求: {n_req}（成功 {n_ok}）  生成 token 合计: {total:,.0f}  "
          f"decode 均值: {statistics.mean(dec) if dec else float('nan'):.1f} tok/s  "
          f"TTFT 均值: {statistics.mean(ttft) if ttft else float('nan'):.3f} s")
    print(f"监控采样: {len(mon)}  监控启动→首个请求完成: {cold_load_s:.0f}s（含冷加载）  "
          f"wired 首个请求完成时: {w_first_tok:.2f} GiB → 末: {w_last:.2f} GiB  "
          f"其后 {tokens_after_first:,.0f} token 总体 {overall_kib:.1f} KiB/token")
    print("注：第 1 段包含冷加载与首个请求的填充，解读趋势时以第 2 段起为准。")
    print(f"内存健康: 压缩器 {comp_s[0] if comp_s else float('nan'):.2f}→{comp_s[-1] if comp_s else float('nan'):.2f} GiB  "
          f"swap {swap_s[0] if swap_s else float('nan'):.0f}→{swap_s[-1] if swap_s else float('nan'):.0f} MiB  "
          f"available 最低 {min_avail if min_avail is not None else float('nan'):.2f} GiB")
    print()
    hdr = (f"{'段':>3s} {'token 起':>9s} {'token 止':>9s} {'wired起':>8s} {'wired止':>8s} "
           f"{'Δwired':>8s} {'KiB/tok':>8s} {'minAvail':>9s} {'maxCompr':>9s} {'maxSwap':>8s}")
    print(hdr)
    for s in segs:
        print(f"{s['index']:3d} {s['tokens_from']:9,.0f} {s['tokens_to']:9,.0f} "
              f"{s['wired_from']:8.2f} {s['wired_to']:8.2f} {s['delta_wired']:+8.2f} {s['kib_per_tok']:8.1f} "
              f"{(s['min_avail'] if s['min_avail'] is not None else float('nan')):9.2f} "
              f"{(s['max_comp'] if s['max_comp'] is not None else float('nan')):9.2f} "
              f"{(s['max_swap'] if s['max_swap'] is not None else float('nan')):8.0f}")
    if tail_tokens > 0:
        print(f"尾段（不足 {S:,} token，未计入判定）: tokens {n_seg * S:,.0f}→{total:,.0f}  "
              f"wired {w_full_end:.2f}→{w_last:.2f} GiB  "
              f"{(w_last - w_full_end) * GIB / tail_tokens:.1f} KiB/token")
    print()
    print(f"判定: {verdict} — {detail}")
    print(f"测量有效性: {'有效' if measurement_valid else '受污染（' + '；'.join(reasons) + '）'}")
    if verdict == "plateau" and measurement_valid:
        print("→ 加长 warmup 可行：缓存已趋平，可按稳态基线重跑 sweep。")
    elif verdict == "linear":
        print("→ 加长 warmup 无意义：填充速率未衰减，应改用 A-B-A / 交错 baseline 设计。")
    elif verdict == "decaying":
        print("→ 仍在衰减：延长观察或加大预热 token 量后再判。")
    elif not measurement_valid:
        print("→ 本次测量被内存压力污染，需先释放内存再重跑诊断。")

    if args.out_json:
        payload = {
            "root": str(root),
            "requests_source": src,
            "total_tokens": total,
            "n_requests": n_req,
            "n_success": n_ok,
            "cold_load_s": cold_load_s,
            "wired_first_request_done": w_first_tok,
            "tokens_after_first_request": tokens_after_first,
            "wired_last": w_last,
            "overall_kib_per_tok": overall_kib,
            "segment_tokens": S,
            "segments": segs,
            "tail": {"tokens": tail_tokens, "wired_from": w_full_end, "wired_to": w_last},
            "verdict": verdict,
            "verdict_detail": detail,
            "measurement_valid": measurement_valid,
            "pollution_reasons": reasons,
            "memory": {
                "compressor_from": comp_s[0] if comp_s else None,
                "compressor_to": comp_s[-1] if comp_s else None,
                "swap_from": swap_s[0] if swap_s else None,
                "swap_to": swap_s[-1] if swap_s else None,
                "min_available": min_avail,
            },
        }
        Path(args.out_json).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[json] {args.out_json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
