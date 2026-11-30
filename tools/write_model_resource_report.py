# -*- coding: utf-8 -*-
"""Generate a resource-pressure vs model-metric report for the 10K/300 eval.

Inputs:
  - model metrics: <model_root>/bench/stage_*_requests.jsonl
  - stressor metrics: <stressor_root>/{cpu,memory,bandwidth}_status.jsonl
  - powermetrics-derived monitor: <model_root>/monitor/metrics.jsonl

The report uses the model-eval time window inferred from request timestamps.
Resource values are stage means; model metrics are stage sums/means.
"""
from __future__ import annotations

import argparse
import base64
import csv
import glob
import html
import json
import math
import os
import re
import statistics
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

TZ = timezone(timedelta(hours=8))
RESOURCES = ["cpu", "gpu", "memory", "bandwidth"]
RESOURCE_LABEL = {
    "cpu": "CPU used %",
    "gpu": "GPU HW active residency %",
    "memory": "Machine memory used %",
    "bandwidth": "Stressor bandwidth % of 273 GB/s",
}
METRICS = ["prefill_tokens", "decode_tokens", "prefill_tps", "decode_tps", "client_e2e_s"]
METRIC_LABEL = {
    "prefill_tokens": "prefill_tokens (sum per stage)",
    "decode_tokens": "decode_tokens (sum per stage)",
    "prefill_tps": "prefill_tps (mean per stage)",
    "decode_tps": "decode_tps (mean per stage)",
    "client_e2e_s": "client_e2e_s (mean per stage)",
}
METRIC_YLABEL = {
    "prefill_tokens": "prefill_tokens",
    "decode_tokens": "decode_tokens",
    "prefill_tps": "prefill_tps (tok/s)",
    "decode_tps": "decode_tps (tok/s)",
    "client_e2e_s": "client_e2e_s (s)",
}


def _valid_float(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _parse_iso(ts: Optional[str]) -> Optional[float]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not path.exists():
        return out
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    return out


def _mean(vals: List[float]) -> Optional[float]:
    vals = [float(v) for v in vals if _valid_float(v)]
    return statistics.fmean(vals) if vals else None


def _sum(vals: List[float]) -> Optional[float]:
    vals = [float(v) for v in vals if _valid_float(v)]
    return float(sum(vals)) if vals else None


def load_model_metrics(model_root: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for path in sorted(model_root.glob("bench/stage_*_requests.jsonl")):
        m = re.search(r"stage_(\d+)_requests\.jsonl$", path.name)
        if not m:
            continue
        concurrency = int(m.group(1))
        reqs = [r for r in _read_jsonl(path) if r.get("success")]
        if not reqs:
            continue
        ts_values = [_parse_iso(r.get("request_start_time") or r.get("first_token_time")) for r in reqs]
        ts_values = [t for t in ts_values if t is not None]
        start_ts, end_ts = min(ts_values), max(ts_values)
        row: Dict[str, Any] = {
            "concurrency": concurrency,
            "n_requests": len(reqs),
            "start_ts": start_ts,
            "end_ts": end_ts,
            "prefill_tokens": _sum([r.get("prefill_tokens") for r in reqs]),
            "decode_tokens": _sum([r.get("decode_tokens", r.get("completion_tokens")) for r in reqs]),
            "prefill_tps": _mean([r.get("prefill_tok_per_s") for r in reqs]),
            "decode_tps": _mean([r.get("decode_tok_per_s") for r in reqs]),
            "client_e2e_s": _mean([r.get("e2e_s") for r in reqs]),
            "ttft_s": _mean([r.get("ttft_s") for r in reqs]),
        }
        rows.append(row)
    rows.sort(key=lambda r: r["concurrency"])
    return rows


def _filter_rows(rows: List[Dict[str, Any]], start_ts: float, end_ts: float) -> List[Dict[str, Any]]:
    return [r for r in rows if start_ts <= float(r.get("timestamp") or r.get("wall_time") or 0) <= end_ts]


def _resource_value(row: Dict[str, Any], resource: str) -> Optional[float]:
    ach = row.get("achieved") or {}
    if resource == "cpu":
        return ach.get("cpu_percent")
    if resource == "memory":
        return ach.get("used_percent")
    if resource == "bandwidth":
        return ach.get("measured_gb_s")
    return None


def load_stressor_metrics(stressor_root: Path, start_ts: float, end_ts: float,
                          theoretical_bw: float) -> Dict[str, List[Dict[str, Any]]]:
    out: Dict[str, List[Dict[str, Any]]] = {}
    for resource in ["cpu", "memory", "bandwidth"]:
        path = stressor_root / f"{resource}_status.jsonl"
        all_rows = _read_jsonl(path)
        selected = []
        for r in all_rows:
            ts = float(r.get("timestamp") or 0)
            if start_ts <= ts <= end_ts:
                v = _resource_value(r, resource)
                if _valid_float(v):
                    item = {"timestamp": ts, "value": float(v)}
                    if resource == "bandwidth":
                        item["value_percent"] = float(v) / theoretical_bw * 100.0
                    selected.append(item)
        selected.sort(key=lambda r: r["timestamp"])
        out[resource] = selected
    return out


def load_monitor_metrics(monitor_path: Path, start_ts: float, end_ts: float) -> List[Dict[str, Any]]:
    selected: List[Dict[str, Any]] = []
    if not monitor_path.exists():
        return selected
    with monitor_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            ts = float(r.get("wall_time") or 0)
            if start_ts <= ts <= end_ts:
                selected.append(r)
    return selected


def add_stage_resource_means(model_rows: List[Dict[str, Any]], stressor_rows: Dict[str, List[Dict[str, Any]]],
                             monitor_rows: List[Dict[str, Any]], theoretical_bw: float) -> None:
    for row in model_rows:
        s, e = row["start_ts"], row["end_ts"]

        # CPU/GPU/memory come from the powermetrics-derived monitor stream.
        cpu_vals = []
        mem_vals = []
        gpu_usage = []
        gpu_power = []
        gpu_freq = []
        for r in monitor_rows:
            ts = float(r.get("wall_time") or 0)
            if not (s <= ts <= e):
                continue
            c = r.get("cpu") or {}
            if _valid_float(c.get("used_percent")):
                cpu_vals.append(float(c["used_percent"]))
            m = r.get("memory") or {}
            used_gib = m.get("used_gib_approx")
            total_gib = m.get("total_gib")
            if _valid_float(used_gib) and _valid_float(total_gib) and float(total_gib) > 0:
                mem_vals.append(float(used_gib) / float(total_gib) * 100.0)
            g = r.get("gpu") or {}
            if _valid_float(g.get("gpu_usage_percent")):
                gpu_usage.append(float(g["gpu_usage_percent"]))
            if _valid_float(g.get("gpu_power_mw")):
                gpu_power.append(float(g["gpu_power_mw"]))
            if _valid_float(g.get("gpu_freq_mhz")):
                gpu_freq.append(float(g["gpu_freq_mhz"]))
        row["cpu_mean"] = _mean(cpu_vals)
        row["memory_mean"] = _mean(mem_vals)
        row["gpu_mean"] = _mean(gpu_usage)
        row["gpu_power_mw_mean"] = _mean(gpu_power)
        row["gpu_freq_mhz_mean"] = _mean(gpu_freq)

        # The monitor stream does not expose a DRAM bandwidth counter, so bandwidth
        # remains sourced from baseline_stressors.
        bandwidth_vals = [r["value"] for r in stressor_rows.get("bandwidth", []) if s <= r["timestamp"] <= e]
        row["bandwidth_mean"] = _mean(bandwidth_vals)
        row["bandwidth_mean_percent"] = _mean([v / theoretical_bw * 100.0 for v in bandwidth_vals])


def _pearson(x: List[float], y: List[float]) -> Optional[float]:
    if len(x) < 3 or len(set(x)) < 2 or len(set(y)) < 2:
        return None
    try:
        return float(np.corrcoef(x, y)[0, 1])
    except Exception:
        return None


def plot_metric(metric: str, model_rows: List[Dict[str, Any]], out_png: Path) -> None:
    fig, axes = plt.subplots(2, 2, figsize=(12, 9))
    axes = axes.ravel()
    for ax, resource in zip(axes, RESOURCES):
        if resource == "gpu":
            key = "gpu_mean"
        elif resource == "bandwidth":
            key = "bandwidth_mean_percent"
        else:
            key = f"{resource}_mean"
        pts = []
        for r in model_rows:
            x = r.get(key)
            y = r.get(metric)
            if _valid_float(x) and _valid_float(y):
                pts.append((float(x), float(y), r["concurrency"]))
        pts.sort(key=lambda p: p[0])
        if pts:
            xs, ys, labels = zip(*pts)
            ax.plot(xs, ys, marker="o", linewidth=1.6, color="#1f77b4")
            for x, y, label in pts:
                ax.annotate(f"c={label}", (x, y), textcoords="offset points", xytext=(5, 5), fontsize=8)
            if len(pts) >= 3 and len(set(xs)) > 1:
                coef = np.polyfit(xs, ys, 1)
                x_line = np.linspace(min(xs), max(xs), 100)
                ax.plot(x_line, np.polyval(coef, x_line), linestyle="--", linewidth=1.2, color="#ef4444", alpha=0.8)
        else:
            ax.text(0.5, 0.5, "no data", ha="center", va="center", transform=ax.transAxes, color="0.5")
        ax.set_title(resource)
        ax.set_xlabel(RESOURCE_LABEL[resource])
        ax.set_ylabel(METRIC_YLABEL[metric])
        ax.grid(True, linestyle="--", alpha=0.4)
    fig.suptitle(METRIC_LABEL[metric])
    fig.tight_layout(rect=[0, 0, 1, 0.96])
    fig.savefig(out_png, dpi=130)
    plt.close(fig)


def plot_timeline(model_rows: List[Dict[str, Any]], stressor_rows: Dict[str, List[Dict[str, Any]]],
                  monitor_rows: List[Dict[str, Any]], out_png: Path) -> None:
    fig, axes = plt.subplots(2, 2, figsize=(14, 9))
    axes = axes.ravel()
    # CPU
    ax = axes[0]
    rows = [r for r in stressor_rows.get("cpu", [])]
    if rows:
        ax.plot([datetime.fromtimestamp(r["timestamp"], TZ) for r in rows], [r["value"] for r in rows], linewidth=1.0)
    ax.set_title("CPU used %")
    ax.set_ylabel("CPU used %")
    # GPU
    ax = axes[1]
    gpu_rows = [(float(r.get("wall_time") or 0), (r.get("gpu") or {}).get("gpu_usage_percent"))
                for r in monitor_rows]
    gpu_rows = [(t, v) for t, v in gpu_rows if _valid_float(t) and _valid_float(v)]
    if gpu_rows:
        gpu_rows.sort()
        ax.plot([datetime.fromtimestamp(t, TZ) for t, _ in gpu_rows], [v for _, v in gpu_rows], linewidth=1.0)
    ax.set_title("GPU HW active residency %")
    ax.set_ylabel("GPU usage %")
    # Memory
    ax = axes[2]
    rows = [r for r in stressor_rows.get("memory", [])]
    if rows:
        ax.plot([datetime.fromtimestamp(r["timestamp"], TZ) for r in rows], [r["value"] for r in rows], linewidth=1.0)
    ax.set_title("Machine memory used %")
    ax.set_ylabel("Memory used %")
    # Bandwidth
    ax = axes[3]
    rows = [r for r in stressor_rows.get("bandwidth", [])]
    if rows:
        ax.plot([datetime.fromtimestamp(r["timestamp"], TZ) for r in rows], [r.get("value_percent", r["value"]) for r in rows], linewidth=1.0)
    ax.set_title("Stressor bandwidth % of 273 GB/s")
    ax.set_ylabel("Bandwidth %")
    for ax in axes:
        ax.grid(True, linestyle="--", alpha=0.4)
        import matplotlib.dates as mdates
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=TZ))
    fig.autofmt_xdate()
    fig.suptitle("Resource timeline within model-eval window")
    fig.tight_layout(rect=[0, 0, 1, 0.96])
    fig.savefig(out_png, dpi=130)
    plt.close(fig)


def _b64_image(path: Path) -> str:
    return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def _fmt(v: Any, nd: int = 4) -> str:
    return "N/A" if v is None else f"{float(v):.{nd}f}"


def write_outputs(model_rows: List[Dict[str, Any]], stressor_rows: Dict[str, List[Dict[str, Any]]],
                  monitor_rows: List[Dict[str, Any]], out_dir: Path, start_dt: datetime, end_dt: datetime) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "metrics.json").open("w", encoding="utf-8") as f:
        json.dump(model_rows, f, ensure_ascii=False, indent=2, default=str)
    with (out_dir / "metrics.csv").open("w", encoding="utf-8", newline="") as f:
        fields = ["concurrency", "n_requests", "start_ts", "end_ts", "cpu_mean", "gpu_mean", "memory_mean",
                  "bandwidth_mean", "bandwidth_mean_percent", "gpu_power_mw_mean", "gpu_freq_mhz_mean",
                  "prefill_tokens", "decode_tokens", "prefill_tps", "decode_tps", "client_e2e_s"]
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in model_rows:
            w.writerow({k: r.get(k) for k in fields})

    for metric in METRICS:
        plot_metric(metric, model_rows, out_dir / f"{metric}.png")
    plot_timeline(model_rows, stressor_rows, monitor_rows, out_dir / "resource_timeline.png")

    lines = [
        "# Qwen3.8-27B 10K/300题 资源压力 vs 模型指标报告",
        "",
        f"> 模型评测窗口：{start_dt.strftime('%Y-%m-%d %H:%M:%S')} → {end_dt.strftime('%Y-%m-%d %H:%M:%S')}（Asia/Shanghai）",
        "> 数据源：模型指标来自 `qwen38-27b-10k-300-20261127-172959/bench/stage_*_requests.jsonl`；",
        "> CPU/GPU/内存来自 powermetrics 派生的 `monitor/metrics.jsonl`；带宽来自 `baseline_stressors/bandwidth_status.jsonl`。",
        "",
        "## 1. 模型指标总览",
        "",
        "| 并发 | n_requests | prefill_tokens | decode_tokens | prefill_tps | decode_tps | client_e2e_s |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in model_rows:
        lines.append(
            f"| {r['concurrency']} | {r['n_requests']} | {_fmt(r['prefill_tokens'],0)} | {_fmt(r['decode_tokens'],0)} | "
            f"{_fmt(r['prefill_tps'],2)} | {_fmt(r['decode_tps'],2)} | {_fmt(r['client_e2e_s'],3)} |"
        )
    lines += [
        "",
        "## 2. 资源指标总览",
        "",
        "| 并发 | CPU used % | GPU usage % | Memory used % | Bandwidth GB/s | Bandwidth % of 273 |",
        "|---:|---:|---:|---:|---:|---:|",
    ]
    for r in model_rows:
        lines.append(
            f"| {r['concurrency']} | {_fmt(r.get('cpu_mean'),2)} | {_fmt(r.get('gpu_mean'),2)} | "
            f"{_fmt(r.get('memory_mean'),2)} | {_fmt(r.get('bandwidth_mean'),2)} | {_fmt(r.get('bandwidth_mean_percent'),2)} |"
        )
    lines += [
        "",
        "## 3. 各模型指标 vs 资源指标",
        "",
    ]
    for metric in METRICS:
        lines += [f"### {METRIC_LABEL[metric]}", "", f"![{metric}]({metric}.png)", ""]
        lines.append("| 资源 | 相关性 r | " + " | ".join(f"c={r['concurrency']}" for r in model_rows) + " |")
        lines.append("|---|---:|" + "---:" * len(model_rows))
        for resource in RESOURCES:
            if resource == "gpu":
                key = "gpu_mean"
            elif resource == "bandwidth":
                key = "bandwidth_mean_percent"
            else:
                key = f"{resource}_mean"
            xs = [float(r[key]) for r in model_rows if _valid_float(r.get(key)) and _valid_float(r.get(metric))]
            ys = [float(r[metric]) for r in model_rows if _valid_float(r.get(key)) and _valid_float(r.get(metric))]
            r_value = _pearson(xs, ys)
            vals = []
            for row in model_rows:
                v = row.get(metric)
                vals.append(_fmt(v, 3))
            lines.append(f"| {resource} | {_fmt(r_value,3)} | " + " | ".join(vals) + " |")
        lines.append("")
    lines += [
        "## 4. 资源时间线",
        "",
        "![resource_timeline](resource_timeline.png)",
        "",
        "## 5. 说明",
        "",
        "- `baseline_stressors` 的目标档位在状态日志中固定为 20%（内存为 6 GiB 占用），没有出现 20/40/60/80 逐档递增；因此资源 X 轴使用实测阶段均值并按升序排列。",
        "- CPU/GPU/内存来自 `powermetrics_qwen38.txt` 派生的 `monitor/metrics.jsonl`；带宽来自 `baseline_stressors/bandwidth_status.jsonl`。",
        "- token 指标为阶段求和；tps / latency 指标为阶段均值。",
        "",
    ]
    (out_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")

    metric_sections = []
    for metric in METRICS:
        img_path = out_dir / f"{metric}.png"
        metric_sections.append(f"""
<section class="card">
  <h2>{html.escape(METRIC_LABEL[metric])}</h2>
  <img class="chart" src="{_b64_image(img_path)}" alt="{html.escape(METRIC_LABEL[metric])}" />
</section>""")
    resource_timeline = f"""
<section class="card">
  <h2>资源时间线</h2>
  <img class="chart" src="{_b64_image(out_dir / 'resource_timeline.png')}" alt="resource timeline" />
</section>"""
    model_table_rows = []
    for r in model_rows:
        model_table_rows.append(
            f"<tr><td>{r['concurrency']}</td><td>{r['n_requests']}</td><td>{_fmt(r['prefill_tokens'],0)}</td>"
            f"<td>{_fmt(r['decode_tokens'],0)}</td><td>{_fmt(r['prefill_tps'],2)}</td><td>{_fmt(r['decode_tps'],2)}</td>"
            f"<td>{_fmt(r['client_e2e_s'],3)}</td></tr>"
        )
    resource_table_rows = []
    for r in model_rows:
        resource_table_rows.append(
            f"<tr><td>{r['concurrency']}</td><td>{_fmt(r.get('cpu_mean'),2)}</td><td>{_fmt(r.get('gpu_mean'),2)}</td>"
            f"<td>{_fmt(r.get('memory_mean'),2)}</td><td>{_fmt(r.get('bandwidth_mean'),2)}</td>"
            f"<td>{_fmt(r.get('bandwidth_mean_percent'),2)}</td></tr>"
        )
    css = """
:root { --bg:#f5f7fb; --ink:#1f2937; --muted:#6b7280; --line:#e5e7eb; --blue:#2563eb; --card:#fff; }
* { box-sizing:border-box; }
body { margin:0; font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif; color:var(--ink); background:var(--bg); line-height:1.55; }
.wrap { max-width:1180px; margin:0 auto; padding:32px 20px 80px; }
header { background:linear-gradient(135deg,#0f172a,#1e3a8a); color:#fff; border-radius:16px; padding:28px 32px; }
header h1 { margin:0 0 8px; font-size:26px; }
header p { margin:3px 0; color:#cbd5e1; }
.badge { display:inline-block; background:rgba(255,255,255,.14); border:1px solid rgba(255,255,255,.25); padding:2px 10px; border-radius:999px; margin-right:6px; font-size:12px; }
section { background:var(--card); border:1px solid var(--line); border-radius:14px; padding:18px 22px; margin:16px 0; }
h2 { font-size:20px; margin:0 0 12px; }
img.chart { width:100%; height:auto; border:1px solid var(--line); border-radius:10px; }
table { border-collapse:collapse; width:100%; font-size:13px; margin:10px 0; }
th,td { border:1px solid var(--line); padding:8px 9px; text-align:left; vertical-align:top; }
th { background:#f8fafc; color:#334155; font-weight:600; }
.muted { color:var(--muted); font-size:12px; }
.footer { color:var(--muted); font-size:12px; margin-top:30px; border-top:1px solid var(--line); padding-top:14px; }
code { background:#f1f5f9; padding:1px 5px; border-radius:4px; font-size:12px; }
"""
    body = f"""
<div class="wrap">
<header>
  <h1>Qwen3.8-27B 10K/300题 资源压力 vs 模型指标报告</h1>
  <p>模型评测窗口 {start_dt.strftime('%Y-%m-%d %H:%M:%S')} → {end_dt.strftime('%Y-%m-%d %H:%M:%S')}（Asia/Shanghai）</p>
  <p><span class="badge">Qwen3.8-27B</span><span class="badge">10K output</span><span class="badge">300 questions</span><span class="badge">M5 Pro / 64GB</span></p>
</header>
<section class="card">
  <h2>数据与口径</h2>
  <p class="muted">模型指标来自 <code>qwen38-27b-10k-300-20261127-172959/bench/stage_*_requests.jsonl</code>。</p>
  <p class="muted">CPU/GPU/内存来自 <code>powermetrics_qwen38.txt</code> 派生的 <code>monitor/metrics.jsonl</code>；带宽来自 <code>baseline_stressors/bandwidth_status.jsonl</code>。</p>
  <p class="muted">资源 X 轴使用各阶段的实测均值，并按升序排列；baseline_stressors 目标档位固定为 20%，未形成逐档递增。</p>
  <p class="muted">token 指标为阶段求和；tps / latency 指标为阶段均值。</p>
</section>
<section class="card">
  <h2>模型指标总览</h2>
  <table>
    <thead><tr><th>并发</th><th>n_requests</th><th>prefill_tokens</th><th>decode_tokens</th><th>prefill_tps</th><th>decode_tps</th><th>client_e2e_s</th></tr></thead>
    <tbody>{''.join(model_table_rows)}</tbody>
  </table>
</section>
<section class="card">
  <h2>资源指标总览</h2>
  <table>
    <thead><tr><th>并发</th><th>CPU used %</th><th>GPU usage %</th><th>Memory used %</th><th>Bandwidth GB/s</th><th>Bandwidth % of 273</th></tr></thead>
    <tbody>{''.join(resource_table_rows)}</tbody>
  </table>
</section>
{''.join(metric_sections)}
{resource_timeline}
<div class="footer">
  生成时间：2026-11-28（Asia/Shanghai）｜数据源：<code>qwen38-27b-10k-300-20261127-172959</code>、<code>baseline_stressors</code>、<code>powermetrics_qwen38.txt</code>
</div>
</div>
"""
    html_text = f"""<!DOCTYPE html>\n<html lang=\"zh-CN\">\n<head>\n<meta charset=\"UTF-8\">\n<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">\n<title>Qwen3.8-27B 10K/300题 资源压力 vs 模型指标报告</title>\n<style>{css}</style>\n</head>\n<body>{body}</body>\n</html>"""
    (out_dir / "report.html").write_text(html_text, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-root", required=True)
    parser.add_argument("--stressor-root", required=True)
    parser.add_argument("--monitor-file", required=True)
    parser.add_argument("--theoretical-bandwidth-gb-s", type=float, default=273.0)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    model_root = Path(args.model_root)
    stressor_root = Path(args.stressor_root)
    monitor_path = Path(args.monitor_file)
    model_rows = load_model_metrics(model_root)
    if not model_rows:
        print("No model rows found", file=sys.stderr)
        return 1
    start_ts = min(r["start_ts"] for r in model_rows)
    end_ts = max(r["end_ts"] for r in model_rows)
    stressor_rows = load_stressor_metrics(stressor_root, start_ts, end_ts, args.theoretical_bandwidth_gb_s)
    monitor_rows = load_monitor_metrics(monitor_path, start_ts, end_ts)
    add_stage_resource_means(model_rows, stressor_rows, monitor_rows, args.theoretical_bandwidth_gb_s)
    out_dir = Path(args.out)
    start_dt = datetime.fromtimestamp(start_ts, TZ)
    end_dt = datetime.fromtimestamp(end_ts, TZ)
    write_outputs(model_rows, stressor_rows, monitor_rows, out_dir, start_dt, end_dt)
    print(f"[done] stages={len(model_rows)} out={out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
