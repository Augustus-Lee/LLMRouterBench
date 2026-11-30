# Qwen3.8-27B 10K/300题 资源压力 vs 模型指标报告

> 模型评测窗口：2026-11-27 17:39:44 → 2026-11-27 20:40:32（Asia/Shanghai）
> 数据源：模型指标来自 `qwen38-27b-10k-300-20261127-172959/bench/stage_*_requests.jsonl`；
> CPU/内存/带宽来自 `baseline_stressors/*_status.jsonl`；GPU 来自 powermetrics 派生的 `monitor/metrics.jsonl`。

## 1. 模型指标总览

| 并发 | n_requests | prefill_tokens | decode_tokens | prefill_tps | decode_tps | server_wall_s | client_e2e_s |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 75 | 14615 | 147890 | 331.11 | 43.43 | N/A | 54.851 |
| 2 | 75 | 14943 | 150606 | 259.18 | 40.93 | N/A | 57.107 |
| 3 | 75 | 13739 | 179998 | 305.54 | 32.83 | N/A | 83.667 |
| 4 | 75 | 12665 | 137689 | 310.53 | 31.86 | N/A | 68.209 |

## 2. 资源指标总览

| 并发 | CPU used % | GPU usage % | Memory used % | Bandwidth GB/s | Bandwidth % of 273 |
|---:|---:|---:|---:|---:|---:|
| 1 | 20.74 | 99.99 | 96.15 | 31.03 | 11.37 |
| 2 | 20.77 | 99.98 | 94.55 | 31.10 | 11.39 |
| 3 | 20.82 | 99.98 | 93.56 | 34.70 | 12.71 |
| 4 | 20.78 | 99.96 | 93.62 | 34.71 | 12.71 |

## 3. 各模型指标 vs 资源指标

### prefill_tokens (sum per stage)

![prefill_tokens](prefill_tokens.png)

| 资源 | 相关性 r | c=1 | c=2 | c=3 | c=4 |
|---|---:|---:---:---:---:
| cpu | -0.389 | 14615.000 | 14943.000 | 13739.000 | 12665.000 |
| gpu | 0.867 | 14615.000 | 14943.000 | 13739.000 | 12665.000 |
| memory | 0.670 | 14615.000 | 14943.000 | 13739.000 | 12665.000 |
| bandwidth | -0.892 | 14615.000 | 14943.000 | 13739.000 | 12665.000 |

### decode_tokens (sum per stage)

![decode_tokens](decode_tokens.png)

| 资源 | 相关性 r | c=1 | c=2 | c=3 | c=4 |
|---|---:|---:---:---:---:
| cpu | 0.724 | 147890.000 | 150606.000 | 179998.000 | 137689.000 |
| gpu | 0.441 | 147890.000 | 150606.000 | 179998.000 | 137689.000 |
| memory | -0.310 | 147890.000 | 150606.000 | 179998.000 | 137689.000 |
| bandwidth | 0.304 | 147890.000 | 150606.000 | 179998.000 | 137689.000 |

### prefill_tps (mean per stage)

![prefill_tps](prefill_tps.png)

| 资源 | 相关性 r | c=1 | c=2 | c=3 | c=4 |
|---|---:|---:---:---:---:
| cpu | -0.290 | 331.109 | 259.178 | 305.541 | 310.530 |
| gpu | 0.033 | 331.109 | 259.178 | 305.541 | 310.530 |
| memory | 0.319 | 331.109 | 259.178 | 305.541 | 310.530 |
| bandwidth | 0.231 | 331.109 | 259.178 | 305.541 | 310.530 |

### decode_tps (mean per stage)

![decode_tps](decode_tps.png)

| 资源 | 相关性 r | c=1 | c=2 | c=3 | c=4 |
|---|---:|---:---:---:---:
| cpu | -0.774 | 43.428 | 40.933 | 32.833 | 31.862 |
| gpu | 0.752 | 43.428 | 40.933 | 32.833 | 31.862 |
| memory | 0.919 | 43.428 | 40.933 | 32.833 | 31.862 |
| bandwidth | -0.985 | 43.428 | 40.933 | 32.833 | 31.862 |

### server_wall_s (mean per stage)

![server_wall_s](server_wall_s.png)

| 资源 | 相关性 r | c=1 | c=2 | c=3 | c=4 |
|---|---:|---:---:---:---:
| cpu | N/A | N/A | N/A | N/A | N/A |
| gpu | N/A | N/A | N/A | N/A | N/A |
| memory | N/A | N/A | N/A | N/A | N/A |
| bandwidth | N/A | N/A | N/A | N/A | N/A |

### client_e2e_s (mean per stage)

![client_e2e_s](client_e2e_s.png)

| 资源 | 相关性 r | c=1 | c=2 | c=3 | c=4 |
|---|---:|---:---:---:---:
| cpu | 0.917 | 54.851 | 57.107 | 83.667 | 68.209 |
| gpu | -0.272 | 54.851 | 57.107 | 83.667 | 68.209 |
| memory | -0.783 | 54.851 | 57.107 | 83.667 | 68.209 |
| bandwidth | 0.875 | 54.851 | 57.107 | 83.667 | 68.209 |

## 4. 资源时间线

![resource_timeline](resource_timeline.png)

## 5. 说明

- `baseline_stressors` 在本次运行中目标档位固定为 20%，未形成逐档递增；因此资源 X 轴使用实测阶段均值并按升序排列。
- GPU 指标来自 `powermetrics_qwen38.txt` 派生的 `monitor/metrics.jsonl`；CPU/内存/带宽来自 `baseline_stressors`。
- `server_wall_s` 在当前模型评测数据中全部为 `null`，因此该项图无实际数据。
- token 指标为阶段求和；tps / latency 指标为阶段均值。
