# 资源占用竞争评测 · 操作 SOP

> 目的：让后续会话直接照本操作，不用重新推导命令和口径。
> 背景/结论详见《资源占用竞争评测_最终方案与结论.md》；本文件只讲「怎么操作」。
> 最后整理：2026-11-30（切题数驱动 140 题 sweep；去掉多并发 ladder，只做资源竞争）。

## 0. 硬性前提（每次先核对）

| 项 | 值 |
|---|---|
| 远端别名 | `macmini-m5-jiuwen`（务必用别名，别裸 IP） |
| 工作目录 | `~/AA`（脚本、venv、校准曲线所在） |
| **模型产物目录** | `~/AA/Qwen3.8-27B`（**本模型所有结果、日志、powermetrics 统一写这里**） |
| Python | `~/AA/.venv-314/bin/python`（含 openai/loguru/datasets/mlx/numpy） |
| 关键脚本 | `tools/stress_sweep_15min.sh`、`tools/resource_stressor.py`、`tools/bench_accuracy_concurrency.py`、`tools/monitor_machine.py` |
| 分片生成（本地） | `tools/sample_140.py` → `tools/make_stress_shards.py` |
| 分片清单（远端） | `~/AA/results/stress_shards/shard_01~13.jsonl`（140 题，共享输入资产，只读） |
| 校准曲线 | `~/AA/results/bandwidth_calibration_clean.json`（机器级共享资产，不随模型目录走） |
| powermetrics 输出 | `~/AA/Qwen3.8-27B/powermetrics_qwen38.txt`（用户手动启动时 `-o` 指定该路径） |
| splash | `/opt/homebrew/bin/splash`，端口 18080，模型 GGUF 见阶段 3 |

## 0.5 题目口径（140 题，由分片脚本固化）

六数据集配额（`seed=42` 确定抽样，与历史矩阵同规则）：

| dataset_id | 题数 |
|---|---:|
| gpqa | 24 |
| mmlupro | 23 |
| math500 | 23 |
| arcc | 23 |
| gsm8k | 23 |
| mmlu | 24 |
| **合计** | **140** |

切成 **13 份分片**（每份覆盖全部 6 个数据集，单档题目来源不单一）：

| 分片 | 档位 | 题数 |
|---|---|---:|
| `shard_01` | baseline（无竞争） | 20 |
| `shard_02~13` | cpu/gpu/bandwidth × 20/40/60/80 | 各 10 |

分片生成（本地执行，结果再同步到远端）：

```bash
cd /Users/augustus/Desktop/LLMBenchmark
python3 tools/sample_140.py --seed 42                # → results/sample_140_seed42.jsonl
python3 tools/make_stress_shards.py                  # → results/stress_shards/shard_01~13.jsonl
```

## 0.6 档位口径（共 13 档）

`stress_sweep_15min.sh` 按调用顺序分片、逐档自管理：

| 顺序 | dim | tier | shard | 语义 |
|---|---|---|---|---|
| 1 | baseline | 0 | shard_01 | 无任何 stressor，正常表现对照基线 |
| 2~5 | cpu | 20/40/60/80 | shard_02~05 | 整机 CPU used%（闭环 PID） |
| 6~9 | gpu | 20/40/60/80 | shard_06~09 | GPU duty%（访存绑定 2048×2048 内核，**不是利用率**） |
| 10~13 | bandwidth | 20/40/60/80 | shard_10~13 | 理论 273 GB/s 的百分比（校准曲线反推 worker） |

## 0.7 产物目录约定

Qwen3.8-27B 相关产物统一归档到 `~/AA/Qwen3.8-27B/`：

| 内容 | 路径（jiuwen） |
|---|---|
| sweep 结果 | `~/AA/Qwen3.8-27B/results/stress_sweep_<TS>/` |
| 每档子目录 | `stress_sweep_<TS>/${dim}_${tier}/`（内含 `monitor/`、`bench/`、`stressor_status.jsonl` 等） |
| sweep 启动器日志/PID | `~/AA/Qwen3.8-27B/results/stress_sweep_run_<TS>.log`、`stress_sweep.pid` |
| splash 日志/PID（AI 启动时） | `~/AA/Qwen3.8-27B/results/splash_serve_<TS>.log`、`splash_serve.pid` |
| powermetrics 输出 | `~/AA/Qwen3.8-27B/powermetrics_qwen38.txt` |

- 历史旧结果仍留在 `~/AA/results/`（如 `contention_qwen38_20261127_105102/`），只读引用，不迁移、不清理。
- 换其他模型评测时，建同级新目录（如 `~/AA/<模型名>/`），不要混写进别人的模型目录。

## 0.8 代码与脚本版本检查

```bash
# 远端代码是否落后 origin/main（fetch 只读；确认落后才 pull，工作区有改动时先看 status）
ssh macmini-m5-jiuwen 'cd ~/AA && git fetch --quiet; git log --oneline HEAD..@{u}; git status --short --branch | head -5'

# 竞争矩阵脚本必须是指向模型目录的新版（题数驱动 140 题）
ssh macmini-m5-jiuwen 'grep -n "Qwen3.8-27B\|stress_shards\|run_dim baseline" ~/AA/tools/stress_sweep_15min.sh | head -10'
```

version grep 无 `stress_shards`/`run_dim baseline` 输出 = 远端是旧版，需经用户批准后用本地新版覆盖同步（覆盖远端已有文件须逐次批准，不可静默替换）。

## 1. 阶段 0：前置检查（只读，R0）

```bash
# 1. 进程全景：splash / powermetrics / stressor / monitor / 旧 bench / sweep
ssh macmini-m5-jiuwen 'pgrep -afil "serve-native|splash|powermetrics|resource_stressor|monitor_machine|bench_accuracy_concurrency|stress_sweep"'

# 2. 脚本、分片、校准就位
ssh macmini-m5-jiuwen 'ls -la ~/AA/tools/stress_sweep_15min.sh ~/AA/tools/resource_stressor.py ~/AA/tools/bench_accuracy_concurrency.py ~/AA/results/bandwidth_calibration_clean.json ~/AA/results/stress_shards/'

# 3. 模型产物目录就位（不存在则新建，属 R1）
ssh macmini-m5-jiuwen 'mkdir -p ~/AA/Qwen3.8-27B/results ~/AA/Qwen3.8-27B/monitor && ls -ld ~/AA/Qwen3.8-27B'

# 4. 内存水位（判断磁盘/内存余量；本轮无常驻内存档，仅确认健康）
ssh macmini-m5-jiuwen 'vm_stat | head -5; sysctl vm.swapusage; top -l 1 -s 0 -n 0 2>/dev/null | grep -i "CPU usage"'
```

判据：分片目录 `~/AA/results/stress_shards/` 下应有 `shard_01~13.jsonl`（13 个，行数 20+10×12=140）；缺分片先走阶段 1 同步。

## 2. 阶段 1：生成并同步分片（R1/R2）

分片是「题数驱动」的输入资产，本地生成后同步到远端只读目录：

```bash
# 本地生成（已在 0.5 节给出命令），核对行数
cd /Users/augustus/Desktop/LLMBenchmark
wc -l results/stress_shards/shard_*.jsonl          # 期望 20 + 10×12 = 140

# 同步到远端（scp/rsync 到批准工作区；覆盖远端已有分片前先核对，不可静默替换）
scp results/stress_shards/shard_*.jsonl macmini-m5-jiuwen:~/AA/results/stress_shards/
```

验证：`ssh macmini-m5-jiuwen 'wc -l ~/AA/results/stress_shards/shard_*.jsonl'` 看到 13 个文件、合计 140 行。

## 3. 阶段 2：启动 splash（R2，须批准；用户手动启动则跳过本段）

```bash
ssh macmini-m5-jiuwen 'cd ~/AA && MD=$HOME/AA/Qwen3.8-27B && TS=$(date +%Y%m%d_%H%M%S) && nohup /opt/homebrew/bin/splash serve \
  --model "Qwen/Qwen3.8-27B" \
  --model-dir /Users/jiuwen/Models/splash/Qwen3.8-27B-GGUF/Qwen3.8-27B-UD-Q4_K_M.gguf \
  --draft-model /Users/jiuwen/Models/splash/Qwen3.8-27B-DFlash2 \
  --language-only \
  --offline \
  --host 127.0.0.1 \
  --port 18080 \
  --max-context 32K \
  --max-memory 40G \
  --kv-format int8 \
  --state-format bf16 \
  --verify-rows all \
  --queue-size 4 \
  --request-timeout 30m \
  --idle-release 10m \
  > $MD/results/splash_serve_$TS.log 2>&1 < /dev/null & echo $! > $MD/results/splash_serve.pid; echo "splash PID=$(cat $MD/results/splash_serve.pid)"'
```

- 本轮 sweep 固定并发 1，`--queue-size` 只需 ≥1；保留 4 兼容其他用途。
- 等就绪（轮询 /ready，最长 600s，同时盯进程是否死亡）：

```bash
ssh macmini-m5-jiuwen 'MD=$HOME/AA/Qwen3.8-27B; for i in $(seq 1 60); do if curl -fsS -m 3 http://127.0.0.1:18080/ready >/dev/null 2>&1; then echo "READY after ~$((i*10))s"; curl -fsS http://127.0.0.1:18080/ready; break; fi; if ! kill -0 $(cat $MD/results/splash_serve.pid) 2>/dev/null; then echo "SPLASH PROCESS DIED"; tail -30 $MD/results/splash_serve_*.log; exit 1; fi; sleep 10; done'
```

判据：`{"status":"ready"}`。实测权重热缓存时 ~10s 就绪；冷加载可能数分钟。

## 4. 阶段 3：启动 powermetrics（用户手动，AI 不代劳）

powermetrics 属提权命令，由**用户**手动启动并指定输出路径；AI 任何时候不启动、不停它：

```text
sudo powermetrics -i 1000 --samplers gpu_power,cpu_power -o ~/AA/Qwen3.8-27B/powermetrics_qwen38.txt
```

脚本里 monitor 已按 `--follow-powermetrics --powermetrics-file ~/AA/Qwen3.8-27B/powermetrics_qwen38.txt` 写好，别改回旧路径。

## 5. 阶段 4：启动资源竞争 sweep（R2，须批准）

```bash
ssh macmini-m5-jiuwen 'cd ~/AA && MD=$HOME/AA/Qwen3.8-27B && TS=$(date +%Y%m%d_%H%M%S) && \
nohup bash tools/stress_sweep_15min.sh > $MD/results/stress_sweep_run_$TS.log 2>&1 & echo $! > $MD/results/stress_sweep.pid; echo "sweep PID=$(cat $MD/results/stress_sweep.pid)"'
```

- 脚本自管理：每档起 stressor → 起该档 monitor → 前台 bench 跑分片 → 停 stressor/monitor → 切下一档，全程串行。
- 13 档全跑完约需数小时（取决于答案长度与 `--max-output-tokens 4096`），后台运行即可。

验证（~10s 后）：

```bash
ssh macmini-m5-jiuwen 'kill -0 $(cat ~/AA/Qwen3.8-27B/results/stress_sweep.pid) && echo alive; ls -dt ~/AA/Qwen3.8-27B/results/stress_sweep_* | head -1 | xargs -I{} sh -c "echo {}; tail -3 {}/run.log"'
```

判据：最新 `stress_sweep_<TS>/run.log` 出现 `[unit] baseline 0 ... start`，随后按 `[unit] cpu 20 / 40 / ...` 顺序推进；`baseline_0/` 子目录先生成（无 stressor，正常表现）。

## 6. 阶段 5：验证与进度监控（R0）

```bash
# 进度：run.log 最新几行 + 已生成档位目录
ssh macmini-m5-jiuwen 'OUT=$(ls -dt ~/AA/Qwen3.8-27B/results/stress_sweep_* | head -1); echo $OUT; ls "$OUT"; tail -5 "$OUT/run.log"'

# 每档 workload 行数（bench 逐请求计数，应 ≈ 该分片题数）
ssh macmini-m5-jiuwen 'OUT=$(ls -dt ~/AA/Qwen3.8-27B/results/stress_sweep_* | head -1); wc -l "$OUT"/*/workload.jsonl 2>/dev/null'
```

判据：`[unit] ${dim} ${tier} end ... benchmark_rc=0 workload=<分片题数>`，`baseline` 档 workload≈20，其余档 ≈10。

## 7. 阶段 6：停止与清理（R2，须确认）

**只用记录的 PID 逐个停，禁止按名称批量 kill。** stop 顺序：先停 sweep，再停 AI 启动的 splash；**powermetrics 任何时候都不动**。

```bash
# 1. 停 sweep（父 bash 进程；随后复查其子进程 stressor/monitor/bench）
ssh macmini-m5-jiuwen 'kill $(cat ~/AA/Qwen3.8-27B/results/stress_sweep.pid) 2>/dev/null'

# 2. 复查并补停孤儿子进程（如仍在跑，按显示的精确 PID 逐个 kill）
ssh macmini-m5-jiuwen 'pgrep -afil "stress_sweep|resource_stressor|monitor_machine|bench_accuracy_concurrency"'

# 3. 停 AI 启动的 splash（仅 splash_serve.pid 存在时；用户手动启动的不动）
ssh macmini-m5-jiuwen 'kill $(cat ~/AA/Qwen3.8-27B/results/splash_serve.pid) 2>/dev/null'
```

注意：sweep 是进程树（bash → 每档 stressor/monitor/bench），kill 父 bash 后需按第 2 条复查残留，仍存活则按精确 PID 逐个补 kill，不得按名称批量杀。

## 8. 关键注意点（实测踩过的坑）

1. **CPU 语义**：CPU stressor 是「整机 total 闭环到 20%」。模型一跑自身 >20%，会退 worker（`converged=false` 属预期）。要「在模型基础上额外 +20%」需改 `resource_stressor.py` CPU closed-loop 为「增量」模式（当前不支持）。
2. **GPU 档是 duty 不是利用率**：`effective_utilization/residency/power` 在 Apple Silicon 上不可当档位轴，只作旁证。
3. **GPU duty 是时间片门控近似**：`burst_s=50ms` + `idle` 交替，模拟的是「平均占用」，非真实多任务空间共享。**平均吞吐/TTFT 均值的单调趋势可信**；但 p99 尾延迟、瞬时抖动这类时序指标会失真，解读时必须标注「时间片门控近似」。
4. **powermetrics 路径**：统一写 `~/AA/Qwen3.8-27B/powermetrics_qwen38.txt`；用户手动启动时 `-o` 指向该路径；脚本 `--powermetrics-file` 已按此写好，别改回旧路径。
5. **baseline 档语义**：`run_dim baseline 0` 无任何 stressor，是「正常表现」对照；其余 12 档才有 stressor。别把 baseline 和别的档混账。
6. **历史结果不迁移**：`~/AA/results/` 下旧矩阵（如 `contention_qwen38_20261127_105102`）只读引用，作纯净对照基线。
7. **分片只读**：`~/AA/results/stress_shards/` 是共享输入资产，切勿覆盖；重新抽样需先核对 `sample_140.py` 的 seed 与 quota。
8. **GPU 算力绑定维度尚未纳入**：当前 gpu 档只有「访存绑定（带宽，影响 decode）」，尚无「算力绑定（影响 prefill）」独立维度；如需补，另议。

## 9. 结果落点

| 数据 | 路径（jiuwen） |
|---|---|
| sweep 结果 | `~/AA/Qwen3.8-27B/results/stress_sweep_<TS>/` |
| 每档子目录（monitor/bench/stressor 状态） | `stress_sweep_<TS>/${dim}_${tier}/` |
| sweep 启动器日志/PID | `~/AA/Qwen3.8-27B/results/stress_sweep_run_<TS>.log`、`stress_sweep.pid` |
| splash 日志/PID（AI 启动） | `~/AA/Qwen3.8-27B/results/splash_serve_<TS>.log`、`splash_serve.pid` |
| powermetrics | `~/AA/Qwen3.8-27B/powermetrics_qwen38.txt` |
| 分片（只读输入） | `~/AA/results/stress_shards/shard_01~13.jsonl` |
| 校准曲线（只读） | `~/AA/results/bandwidth_calibration_clean.json` |
| 历史结果（只读） | `~/AA/results/contention_*` |

本地已拉回的历史目录：`/Users/augustus/Desktop/LLMBenchmark/results/contention_qwen38_20261127_105102/`。

## 10. 当前运行实例

以阶段 0 第一条的 `pgrep` 实际结果为准；无运行实例时本节留空。上轮会话启动的进程（若仍存活按阶段 7 停止）：

| 组件 | PID | 产物 |
|---|---|---|
| （待阶段 0 核对） | — | — |

powermetrics 由用户启动，写 `powermetrics_qwen38.txt`，评测结束后不杀。