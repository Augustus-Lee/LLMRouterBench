#!/bin/bash
# -*- coding: utf-8 -*-
# 缓存预热稳态诊断（Qwen3.8-Flash-Next / SSD offload）
#
# 目的：在「连续流量」下测量 wired 常驻内存随「累计生成 token」的填充速率
#       （KiB/token）是否衰减到 ~0（趋平），以判断"加长 warmup 能否到达稳态"。
#
# 约束（AGENTS.md §7）：
#   - 只在批准工作区内新建产物 <MD>/results/warmup_diag_<TS>/，不覆盖、不删除任何文件
#   - 只启动/停止本次任务自己启动的进程（按记录的精确 PID，且校验命令行）
#     不动 splash 服务、不动 powermetrics、不动他人服务
#   - 前置检查不通过（swap / 压缩器 / 空闲内存 / 端口 / 残留进程 / 路径）直接 abort，
#     不做任何写操作
#
# 用法：
#   bash tools/warmup_cache_diag.sh --dry-run    # 只打印解析后的路径与命令，无任何副作用
#   bash tools/warmup_cache_diag.sh --preflight  # 只做只读前置检查并给结论，无任何副作用
#   bash tools/warmup_cache_diag.sh              # 前置检查通过后执行（R2，需逐项批准）
#
# 可覆盖环境变量（默认值见下）：AA MD PY SHARD_DIR PORT API_MODEL TARGET_MODEL OUT
#   MAX_SWAP_USED_MIB MAX_COMPRESSOR_GIB MIN_FREE_GIB MIN_AVAIL_GIB
#   MAX_COMPRESSOR_GROWTH_GIB MAX_SWAP_GROWTH_MIB MAX_MINUTES WATCH_INTERVAL_S
#   MON_INTERVAL_S MON_DURATION_S MAX_OUTPUT_TOKENS
set -u
set -o noclobber   # 禁止 '>' 覆盖已存在文件

# ---------------------------------------------------------------- 配置
MODEL_NAME="Qwen3.8-Flash-Next"
AA="${AA:-$HOME/AA}"
MD="${MD:-$AA/$MODEL_NAME}"
PY="${PY:-$AA/.venv-314/bin/python}"
SHARD_DIR="${SHARD_DIR:-$AA/results/stress_shards}"
PORT="${PORT:-18082}"
API_MODEL="${API_MODEL:-ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF:Q2_0}"
TARGET_MODEL="${TARGET_MODEL:-Qwen3.8-Flash-Next}"
TS="$(date +%Y%m%d_%H%M%S)"
OUT="${OUT:-$MD/results/warmup_diag_$TS}"
RUN_ID="warmup_diag_${TS}-$$"

# 前置阈值（不满足即 abort）
MAX_SWAP_USED_MIB="${MAX_SWAP_USED_MIB:-2048}"      # 当前 swap 已用上限
MAX_COMPRESSOR_GIB="${MAX_COMPRESSOR_GIB:-2}"       # 压缩器占用上限
MIN_FREE_GIB="${MIN_FREE_GIB:-8}"                   # free+speculative+purgeable 下限
# 运行中 watchdog 阈值（触发即停本次 bench）
MIN_AVAIL_GIB="${MIN_AVAIL_GIB:-4}"
MAX_COMPRESSOR_GROWTH_GIB="${MAX_COMPRESSOR_GROWTH_GIB:-2}"
MAX_SWAP_GROWTH_MIB="${MAX_SWAP_GROWTH_MIB:-512}"
MAX_MINUTES="${MAX_MINUTES:-110}"
WATCH_INTERVAL_S="${WATCH_INTERVAL_S:-30}"
MON_INTERVAL_S="${MON_INTERVAL_S:-2}"
MON_DURATION_S="${MON_DURATION_S:-7200}"
MAX_OUTPUT_TOKENS="${MAX_OUTPUT_TOKENS:-10000}"

MODE="run"
case "${1:-}" in
  --dry-run)   MODE="dry" ;;
  --preflight) MODE="preflight" ;;
  -h|--help)   sed -n '2,30p' "$0"; exit 0 ;;
  "")          ;;
  *) echo "未知参数: $1（--dry-run / --preflight / --help）" >&2; exit 2 ;;
esac

say() { echo "[diag] $*"; }

# ---------------------------------------------------------------- 只读采样
mem_snapshot() {  # 输出: available_gib compressor_gib wired_gib（解析失败时输出 "PARSE_FAIL 0 0"）
  # available 口径与 tools/monitor_machine.py 对齐：free + inactive + purgeable
  vm_stat | awk '
    function num(s) { gsub(/[^0-9]/, "", s); return s + 0 }
    /page size of/ { for (i = 1; i <= NF; i++) if ($i ~ /^[0-9]+$/) { ps = $i + 0; break } }
    /^Pages free:/                   { free = num($NF) }
    /^Pages inactive:/               { inact = num($NF) }
    /^Pages purgeable:/              { purg = num($NF) }
    /^Pages wired down:/             { wired = num($NF) }
    /^Pages occupied by compressor:/ { comp = num($NF) }
    END {
      if (ps <= 0) { print "PARSE_FAIL 0 0"; exit 0 }
      printf "%.2f %.2f %.2f\n", (free+inact+purg)*ps/1073741824, comp*ps/1073741824, wired*ps/1073741824
    }'
}

swap_used_mib() {
  sysctl -n vm.swapusage 2>/dev/null | awk '{ for (i=1;i<=NF;i++) if ($i=="used") { v=$(i+2); sub(/M$/,"",v); print v+0; exit } }'
}

# ---------------------------------------------------------------- 计划打印
print_plan() {
  cat <<PLAN
[diag] 解析后的目标（无副作用）：
  主机/用户        : $(hostname) / $(whoami)
  仓库目录 AA      : $AA
  模型产物目录 MD  : $MD
  Python PY        : $PY
  题目分片目录     : $SHARD_DIR  （13 个 shard，共 140 题；只读拼接，不改原文件）
  输出目录 OUT     : $OUT   （新建；已存在则 abort）
  服务             : http://127.0.0.1:$PORT  api_model=$API_MODEL
  清单文件         : $OUT/manifest_140.jsonl  （cat 拼接，noclobber）
  monitor          : tools/monitor_machine.py --out $OUT/monitor --interval $MON_INTERVAL_S --duration $MON_DURATION_S
                     （不代启 powermetrics；本诊断只需内存/时间序列）
  bench            : tools/bench_accuracy_concurrency.py --engine custom --api-model $API_MODEL \\
                       --target-model $TARGET_MODEL --port $PORT --weight-format gguf --draft-model DFlash2 \\
                       --kv-format int8 --state-format bf16 --quantization Q2_0 --query-source manifest \\
                       --manifest $OUT/manifest_140.jsonl --concurrency 1 --mode stream \\
                       --max-output-tokens $MAX_OUTPUT_TOKENS --temperature 0.0 --top-p 1.0 --seed 42 \\
                       --cache-salt-prefix $RUN_ID --warmup 0 --timeout 3600 --out $OUT/bench \\
                       --live-counters-file $OUT/workload.jsonl
  watchdog         : 每 ${WATCH_INTERVAL_S}s 读 monitor 末行；available<${MIN_AVAIL_GIB}GiB（绝对）/
                     压缩器相对起点涨>${MAX_COMPRESSOR_GROWTH_GIB}GiB / swap 相对起点涨>${MAX_SWAP_GROWTH_MIB}MiB /
                     超 ${MAX_MINUTES} 分钟 / monitor 退出 → 按精确 PID 停本次 bench
  收尾             : 按精确 PID 停本次 monitor；写 $OUT/run_meta.json；不删任何文件
  前置阈值         : swap_used<=${MAX_SWAP_USED_MIB}MiB  压缩器<=${MAX_COMPRESSOR_GIB}GiB  available>=${MIN_FREE_GIB}GiB
PLAN
}

# ---------------------------------------------------------------- 前置检查（只读）
preflight() {
  local fail=0
  say "前置检查（只读）"
  say "  主机/用户: $(hostname) / $(whoami)  pwd=$(pwd)"
  [ "$(hostname)" = "Jiuwen-MacMini" ] || { say "  ✗ 主机不是 Jiuwen-MacMini，停止"; fail=1; }
  [ "$(whoami)" = "jiuwen" ] || { say "  ✗ 用户不是 jiuwen，停止"; fail=1; }

  for p in "$AA" "$MD" "$SHARD_DIR" "$PY" "$AA/tools/monitor_machine.py" "$AA/tools/bench_accuracy_concurrency.py"; do
    [ -e "$p" ] && say "  ✓ 存在: $p" || { say "  ✗ 缺失: $p"; fail=1; }
  done
  [ -e "$OUT" ] && { say "  ✗ 输出目录已存在（禁止覆盖）: $OUT"; fail=1; } || say "  ✓ 输出目录可用（尚不存在）: $OUT"

  local nshard; nshard=$(ls -1 "$SHARD_DIR"/shard_*.jsonl 2>/dev/null | wc -l | tr -d ' ')
  local nq; nq=$(cat "$SHARD_DIR"/shard_*.jsonl 2>/dev/null | wc -l | tr -d ' ')
  say "  分片: ${nshard} 个，共 ${nq} 题"
  [ "${nq:-0}" -gt 0 ] || { say "  ✗ 分片为空"; fail=1; }

  if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN 2>/dev/null | grep -q ":$PORT"; then
    say "  ✓ 端口 $PORT 在监听"
  else
    say "  ✗ 端口 $PORT 无监听（服务未起）"; fail=1
  fi
  if curl -fsS -m 10 "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
    say "  ✓ /health = ok"
  else
    say "  ✗ /health 不可用"; fail=1
  fi

  local left; left=$(pgrep -f "bench_accuracy_concurrency|monitor_machine|resource_stressor|stress_sweep" | tr '\n' ' ')
  if [ -n "${left// /}" ]; then
    say "  ✗ 发现本仓库工具残留进程（不代为 kill，请先确认）: $left"; fail=1
  else
    say "  ✓ 无 bench/monitor/stressor/sweep 残留进程"
  fi

  local free comp wired swap
  read -r free comp wired <<<"$(mem_snapshot)"
  if [ "$free" = "PARSE_FAIL" ]; then
    say "  ✗ vm_stat 解析失败（无法读取内存），停止"; fail=1
  fi
  swap="$(swap_used_mib)"
  say "  内存: available(free+inactive+purge)=${free} GiB  压缩器=${comp} GiB  wired=${wired} GiB  swap_used=${swap} MiB"
  awk -v v="$swap" -v t="$MAX_SWAP_USED_MIB" 'BEGIN{exit !(v>t)}' && { say "  ✗ swap 已用 ${swap} MiB > 阈值 ${MAX_SWAP_USED_MIB} MiB"; fail=1; } || say "  ✓ swap 在阈值内"
  awk -v v="$comp" -v t="$MAX_COMPRESSOR_GIB" 'BEGIN{exit !(v>t)}' && { say "  ✗ 压缩器 ${comp} GiB > 阈值 ${MAX_COMPRESSOR_GIB} GiB"; fail=1; } || say "  ✓ 压缩器在阈值内"
  awk -v v="$free" -v t="$MIN_FREE_GIB" 'BEGIN{exit !(v<t)}' && { say "  ✗ available ${free} GiB < 阈值 ${MIN_FREE_GIB} GiB"; fail=1; } || say "  ✓ available 达标"

  if [ "$fail" -eq 0 ]; then say "前置检查结论: 通过（可执行）"; else say "前置检查结论: 不通过（已停止，未做任何写操作）"; fi
  return "$fail"
}

# ---------------------------------------------------------------- 停止本次进程（精确 PID + 命令行校验）
stop_pid() {
  local pid="$1" expect="$2" label="$3"
  if [ -z "${pid:-}" ]; then say "  [$label] 无 PID 记录，跳过"; return 0; fi
  if ! kill -0 "$pid" 2>/dev/null; then say "  [$label] PID $pid 已退出"; return 0; fi
  local args; args="$(ps -p "$pid" -o args= 2>/dev/null || true)"
  case "$args" in
    *"$expect"*) kill "$pid"; say "  [$label] 已按精确 PID $pid 发送 SIGTERM" ;;
    *)           say "  [$label] PID $pid 命令行不含 '$expect'，拒绝 kill：$args" ;;
  esac
}

# ---------------------------------------------------------------- 主流程
print_plan
if [ "$MODE" = "dry" ]; then
  say "MODE=dry-run：仅打印计划，未做任何检查与写操作"
  exit 0
fi

if ! preflight; then
  [ "$MODE" = "preflight" ] && exit 3
  say "前置检查不通过，未启动任何进程、未创建任何文件"
  exit 3
fi
[ "$MODE" = "preflight" ] && exit 0

cd "$AA" || { say "无法进入 ${AA}，停止"; exit 1; }

START_ISO="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
say "开始执行（R2）：$(date +%H:%M:%S)"

mkdir -p "$OUT" || { say "创建 $OUT 失败，停止"; exit 1; }
say "已新建输出目录: $OUT"

# 1) 拼接 140 题清单（只读源分片；noclobber 防覆盖）
: > "$OUT/manifest_140.jsonl" || { say "创建清单失败，停止"; exit 1; }
for f in "$SHARD_DIR"/shard_*.jsonl; do
  cat "$f" >> "$OUT/manifest_140.jsonl" || { say "拼接 $f 失败，停止"; exit 1; }
done
NQ=$(wc -l < "$OUT/manifest_140.jsonl" | tr -d ' ')
say "清单就绪: $OUT/manifest_140.jsonl（${NQ} 题）"

# 2) 启动 monitor（本次任务自启，记录 PID）
"$PY" tools/monitor_machine.py --out "$OUT/monitor" --interval "$MON_INTERVAL_S" \
  --duration "$MON_DURATION_S" > "$OUT/monitor.log" 2>&1 &
MON_PID=$!
echo "$MON_PID" > "$OUT/monitor.pid"
say "monitor 已启动 PID=$MON_PID"

for i in $(seq 1 30); do
  [ -s "$OUT/monitor/metrics.jsonl" ] && break
  sleep 1
done
[ -s "$OUT/monitor/metrics.jsonl" ] || { say "monitor 30s 内无采样输出，停止"; stop_pid "$MON_PID" "monitor_machine" "monitor"; exit 1; }

read -r BASE_COMP BASE_AVAIL BASE_WIRED BASE_SWAP <<<"$(tail -n 1 "$OUT/monitor/metrics.jsonl" | "$PY" -c '
import json,sys
r=json.loads(sys.stdin.read()); m=r.get("memory") or {}; s=r.get("swap") or {}
print(m.get("compressor_occupied_gib") or 0, m.get("available_gib_approx") or 0,
      m.get("wired_gib") or 0, s.get("used_mib") or 0)')"
say "起点: 压缩器=${BASE_COMP} GiB  available=${BASE_AVAIL} GiB  wired=${BASE_WIRED} GiB  swap=${BASE_SWAP} MiB"

# 3) 启动 bench（本次任务自启，记录 PID）
"$PY" tools/bench_accuracy_concurrency.py \
  --engine custom \
  --api-model "$API_MODEL" \
  --target-model "$TARGET_MODEL" \
  --port "$PORT" \
  --weight-format gguf \
  --draft-model DFlash2 \
  --kv-format int8 \
  --state-format bf16 \
  --quantization Q2_0 \
  --query-source manifest \
  --manifest "$OUT/manifest_140.jsonl" \
  --concurrency 1 \
  --mode stream \
  --max-output-tokens "$MAX_OUTPUT_TOKENS" \
  --temperature 0.0 \
  --top-p 1.0 \
  --seed 42 \
  --cache-salt-prefix "$RUN_ID" \
  --warmup 0 \
  --timeout 3600 \
  --out "$OUT/bench" \
  --live-counters-file "$OUT/workload.jsonl" \
  > "$OUT/bench.log" 2>&1 &
BENCH_PID=$!
echo "$BENCH_PID" > "$OUT/bench.pid"
say "bench 已启动 PID=${BENCH_PID}（$(date +%H:%M:%S)）"

# 4) watchdog：只读轮询 + 触发即停本次 bench
STOP_REASON=""
T0=$(date +%s)
while kill -0 "$BENCH_PID" 2>/dev/null; do
  sleep "$WATCH_INTERVAL_S"
  kill -0 "$BENCH_PID" 2>/dev/null || break
  if ! kill -0 "$MON_PID" 2>/dev/null; then STOP_REASON="monitor 进程退出"; break; fi
  LINE="$(tail -n 1 "$OUT/monitor/metrics.jsonl" 2>/dev/null || true)"
  [ -n "$LINE" ] || { STOP_REASON="monitor 无采样输出"; break; }
  read -r A_AVAIL A_COMP A_SWAP A_WIRED <<<"$(printf '%s' "$LINE" | "$PY" -c '
import json,sys
r=json.loads(sys.stdin.read()); m=r.get("memory") or {}; s=r.get("swap") or {}
print(m.get("available_gib_approx") or 0, m.get("compressor_occupied_gib") or 0, s.get("used_mib") or 0, m.get("wired_gib") or 0)')"
  NOW=$(date +%s); ELAPSED=$(( (NOW - T0) / 60 ))
  DONE_Q=$(wc -l < "$OUT/workload.jsonl" 2>/dev/null | tr -d ' '); DONE_Q="${DONE_Q:-0}"
  say "t=${ELAPSED}min available=${A_AVAIL} GiB 压缩器=${A_COMP} GiB swap=${A_SWAP} MiB wired=${A_WIRED} GiB  已完成=${DONE_Q} 题"
  awk -v v="$A_AVAIL" -v t="$MIN_AVAIL_GIB" 'BEGIN{exit !(v<t)}' && { STOP_REASON="available ${A_AVAIL} GiB < ${MIN_AVAIL_GIB} GiB"; break; }
  awk -v v="$A_COMP" -v b="$BASE_COMP" -v t="$MAX_COMPRESSOR_GROWTH_GIB" 'BEGIN{exit !((v-b)>t)}' && { STOP_REASON="压缩器增长超过 ${MAX_COMPRESSOR_GROWTH_GIB} GiB"; break; }
  awk -v v="$A_SWAP" -v b="$BASE_SWAP" -v t="$MAX_SWAP_GROWTH_MIB" 'BEGIN{exit !((v-b)>t)}' && { STOP_REASON="swap 相对起点增长 $(awk -v v="$A_SWAP" -v b="$BASE_SWAP" 'BEGIN{printf "%.0f", v-b}') MiB > ${MAX_SWAP_GROWTH_MIB} MiB（起点 ${BASE_SWAP} MiB）"; break; }
  [ "$ELAPSED" -ge "$MAX_MINUTES" ] && { STOP_REASON="达到 ${MAX_MINUTES} 分钟上限"; break; }
done

if [ -n "$STOP_REASON" ]; then
  say "触发停止条件: $STOP_REASON"
  stop_pid "$BENCH_PID" "bench_accuracy_concurrency" "bench"
  for i in $(seq 1 30); do kill -0 "$BENCH_PID" 2>/dev/null || break; sleep 2; done
fi
wait "$BENCH_PID" 2>/dev/null; BENCH_RC=$?
say "bench 结束 rc=${BENCH_RC}（$(date +%H:%M:%S)）"

# 5) 收尾：按精确 PID 停本次 monitor
stop_pid "$MON_PID" "monitor_machine" "monitor"
for i in $(seq 1 15); do kill -0 "$MON_PID" 2>/dev/null || break; sleep 2; done

END_ISO="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
"$PY" - "$OUT" "$START_ISO" "$END_ISO" "$BENCH_RC" "$STOP_REASON" "$NQ" \
      "$BASE_COMP" "$BASE_AVAIL" "$BASE_WIRED" "$BASE_SWAP" <<'PYEOF'
import json, sys
from pathlib import Path
out, start, end, rc, reason, nq, bc, ba, bw, bs = sys.argv[1:11]
meta = {
    "tool": "warmup_cache_diag.sh",
    "out": out,
    "start_utc": start,
    "end_utc": end,
    "bench_rc": int(rc),
    "stop_reason": reason or "",
    "manifest_questions": int(nq),
    "baseline": {"compressor_gib": float(bc), "available_gib": float(ba),
                 "wired_gib": float(bw), "swap_mib": float(bs)},
}
Path(out, "run_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
print("[diag] 已写", Path(out, "run_meta.json"))
PYEOF

say "本次新增产物（不清理）:"
find "$OUT" -maxdepth 2 -type f | sed 's/^/  /'
say "下一步分析（本地或远端均可）:"
say "  python3 tools/analyze_warmup_diag.py --root $OUT"
