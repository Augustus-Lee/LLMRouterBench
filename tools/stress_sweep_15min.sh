#!/bin/bash
# 资源抢占评测（题数驱动）：单维度 × 档位，每档跑固定分片（baseline 与其他档各 15 题），跑完自动切下一档。
#
# 目的：把 195 题完整评测完，同时构造外部资源抢占，观察对各指标的影响。
# 题目：195 题切成 13 份分片（每档 15 题），每档一份，合计 195 题；
#       每份分片都覆盖 6 个数据集（gpqa/mmlupro/math500/arcc/gsm8k/mmlu），保证单档题目来源不单一。
#       分片由 tools/make_stress_shards.py 生成到 results/stress_shards/shard_01~13.jsonl（需同步到远端 $SHARD_DIR）。
# 每档：起单维度 stressor → 起 monitor + bench(并发1，跑分片) → bench 跑完退出 → 停 stressor/monitor。
#
# 档位口径（共 13 档）：
#   baseline（tier 0，shard_01，15 题）：不启动任何 stressor，记录无资源竞争时的正常表现，作为对照基线。
#   cpu/bandwidth 用「整机百分比」档；gpu 用「混合内核（带宽+算力）duty%」档（shard_02~13，各 15 题）：20 40 60 80
#   memory 用「额外分配 GiB」固定单档：5（模型已占 ~87%，固定挤压到 ~95%）
set -u

MD="$HOME/AA/Qwen3.8-27B"
OUT="$MD/results/stress_sweep_$(date +%Y%m%d_%H%M%S)"
mkdir -p "$OUT"
PY="$HOME/AA/.venv-314/bin/python"
SHARD_DIR="$HOME/AA/results/stress_shards"
SHARD_IDX=0

echo "[sweep] out=$OUT start=$(date +%H:%M:%S) mode=题数驱动" | tee "$OUT/run.log"

run_dim() {
  local dim="$1"; shift
  for tier in "$@"; do
    SHARD_IDX=$((SHARD_IDX + 1))
    local shard=$(printf "%s/shard_%02d.jsonl" "$SHARD_DIR" "$SHARD_IDX")
    local unit="$OUT/${dim}_${tier}"
    mkdir -p "$unit"
    echo "[unit] ${dim} ${tier} shard=${SHARD_IDX} start $(date +%H:%M:%S)" | tee -a "$OUT/run.log"

    # 1) stressor（tier>0）
    local stressor_pid=""
    if [ "$tier" != "0" ]; then
      case "$dim" in
        cpu)
          "$PY" tools/resource_stressor.py --kind cpu --target "$tier" --reserve-cores 2 \
            --duration 0 --status-file "$unit/stressor_status.jsonl" > "$unit/stressor.log" 2>&1 &
          stressor_pid=$! ;;
        gpu)
          "$PY" tools/resource_stressor.py --kind gpu --target "$tier" \
            --duration 0 --status-file "$unit/stressor_status.jsonl" > "$unit/stressor.log" 2>&1 &
          stressor_pid=$! ;;
        bandwidth)
          "$PY" tools/resource_stressor.py --kind bandwidth --target "$tier" \
            --theoretical-bandwidth-gb-s 273 --calibration-file results/bandwidth_calibration_clean.json \
            --duration 0 --status-file "$unit/stressor_status.jsonl" > "$unit/stressor.log" 2>&1 &
          stressor_pid=$! ;;
        memory)
          "$PY" tools/resource_stressor.py --kind memory --target 0 --extra-gib "$tier" \
            --max-memory-percent 95 --duration 0 \
            --status-file "$unit/stressor_status.jsonl" > "$unit/stressor.log" 2>&1 &
          stressor_pid=$! ;;
      esac
      echo "$stressor_pid" > "$unit/stressor.pid"
      echo "  stressor_pid=$stressor_pid" | tee -a "$OUT/run.log"
    fi

    sleep 5  # 让 stressor 起压

    # 2) monitor（后台，覆盖该档）
    "$PY" tools/monitor_machine.py --out "$unit/monitor" --interval 2 --duration 7200 \
      --follow-powermetrics --powermetrics-file "$MD/powermetrics_qwen38.txt" \
      > "$unit/monitor.log" 2>&1 &
    local monitor_pid=$!
    echo "$monitor_pid" > "$unit/monitor.pid"

    # 3) bench（前台，跑完分片自动退出：baseline 20 题 / 其余档 10 题）
    "$PY" tools/bench_accuracy_concurrency.py \
      --engine splash-qwen38 \
      --query-source manifest \
      --manifest "$shard" \
      --concurrency 1 \
      --mode stream \
      --max-output-tokens 10000 \
      --temperature 0.0 \
      --top-p 1.0 \
      --seed 42 \
      --warmup 0 \
      --timeout 3600 \
      --out "$unit/bench" \
      --live-counters-file "$unit/workload.jsonl" \
      > "$unit/bench.log" 2>&1
    local bench_rc=$?

    # 4) 停 monitor + stressor
    kill "$monitor_pid" 2>/dev/null
    [ -n "$stressor_pid" ] && kill "$stressor_pid" 2>/dev/null
    sleep 2
    local n=$(wc -l < "$unit/workload.jsonl" 2>/dev/null || echo 0)
    echo "[unit] ${dim} ${tier} end $(date +%H:%M:%S) workload=$n bench_rc=$bench_rc" | tee -a "$OUT/run.log"
  done
}

run_dim baseline 0          # 无资源竞争的正常表现（对照基线）
run_dim cpu 20 40 60 80
run_dim gpu 20 40 60 80
run_dim bandwidth 20 40 60 80

echo "[done] $OUT $(date +%H:%M:%S)" | tee -a "$OUT/run.log"
