#!/usr/bin/env bash
# perf-kit 一键跑测：冻结预期 → 纯引擎压测 → 起服务 → HTTP 压测。
#
# 用法：
#   ./run_perf.sh                 # 首次会自动生成用例并冻结 expected
#   FREEZE=1 ./run_perf.sh        # 强制用当前版本重新冻结 expected
#   DURATION=30 CONCURRENCY=1,4,8 ./run_perf.sh
#   SKIP_HTTP=1 ./run_perf.sh     # 只跑纯引擎
#
# 环境变量：
#   PYTHON      解释器（默认 python3，需已安装 agent-moss）
#   MOSS_BIN    服务命令（默认 agent-moss）
#   PORT        服务端口（默认 19092）
#   WORKERS     服务进程数（默认 1；>1 可测多核吞吐）
#   DATA_DIR    隔离的 AGENT_MOSS_DATA_DIR（默认临时目录）
#   OUT         结果目录（默认 ./results）
#   REPEAT      纯引擎每个用例重复次数（默认 3）
#   CONCURRENCY HTTP 并发档位（默认 1,2,4,8,16）
#   DURATION    每档并发持续秒数（默认 15）
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE"
PY="${PYTHON:-python3}"
MOSS_BIN="${MOSS_BIN:-agent-moss}"
PORT="${PORT:-19092}"
WORKERS="${WORKERS:-1}"
OUT="${OUT:-$HERE/results}"
REPEAT="${REPEAT:-3}"
CONCURRENCY="${CONCURRENCY:-1,2,4,8,16}"
DURATION="${DURATION:-15}"
DATA_DIR="${DATA_DIR:-$(mktemp -d /tmp/perf-kit-data-XXXXXX)}"
HOST_TAG="$(hostname -s 2>/dev/null | tr -d '\n' | tr -c 'A-Za-z0-9_.-' '_')"
mkdir -p "$OUT"

echo "== perf-kit =="
echo "host=$HOST_TAG py=$PY moss=$MOSS_BIN port=$PORT workers=$WORKERS"
echo "data_dir=$DATA_DIR out=$OUT"

# 0) 机器信息（对比 C86 / 鲲鹏时一起带走）
{
  uname -a
  echo "--- cpu ---"
  lscpu 2>/dev/null | grep -E '^(Architecture|Model name|CPU\(s\)|Thread|Core|Socket|MHz|NUMA)' || true
  echo "--- mem ---"
  free -h 2>/dev/null || true
  echo "--- python ---"
  "$PY" -c "import sys,platform; print(sys.version); print(platform.platform())"
  "$PY" -c "import agent_moss; print('agent_moss', agent_moss.__version__, agent_moss.__file__)"
} > "$OUT/meta_${HOST_TAG}.txt" 2>&1 || true
cat "$OUT/meta_${HOST_TAG}.txt"

# 1) 用例不存在则生成
if [ ! -f "$HERE/cases/perf_cases_core.jsonl" ]; then
  "$PY" "$HERE/gen_perf_cases.py"
fi

# 2) 选择与当前安装版本匹配的基线：boostkit 修复版 vs 行内 0.17.51
#    （用修复版才有的 _mask_interp_heredoc 做标记；两者版本号相同，不能只看版本号）
if [ -z "${EXPECTED:-}" ]; then
  if "$PY" -c "import agent_moss.engine.heuristic as h,sys; sys.exit(0 if hasattr(h,'_mask_interp_heredoc') else 1)" 2>/dev/null; then
    EXPECTED="$HERE/cases/expected.json"
  else
    EXPECTED="$HERE/cases/expected_delivery_0.17.51.json"
  fi
fi
echo "expected=$EXPECTED"

# 3) expected 不存在（或强制）则按当前安装版本冻结
if [ ! -f "$EXPECTED" ] || [ "${FREEZE:-0}" = "1" ]; then
  echo "== freeze expected（当前安装版本）=="
  "$PY" "$HERE/freeze_expected.py" --data-dir "$DATA_DIR" --out "$EXPECTED"
fi

# 4) 纯引擎（L1+L2）
if [ "${SKIP_INPROC:-0}" != "1" ]; then
  echo "== bench_inproc =="
  "$PY" "$HERE/bench_inproc.py" \
    --data-dir "$DATA_DIR" --repeat "$REPEAT" --expected "$EXPECTED" \
    --json-out "$OUT/inproc_${HOST_TAG}.json"
fi

# 5) HTTP 服务压测
if [ "${SKIP_HTTP:-0}" != "1" ]; then
  if ! command -v "$MOSS_BIN" >/dev/null 2>&1; then
    echo "找不到 $MOSS_BIN（在 venv 里先 pip install -e . 或设 MOSS_BIN）" >&2
    exit 1
  fi
  echo "== start server =="
  AGENT_MOSS_DISABLE_LLM=1 \
  AGENT_MOSS_POOL_BIZ=0 \
  AGENT_MOSS_SCENARIO=bank,cloud \
  AGENT_MOSS_AUTH_MODE=off \
  AGENT_MOSS_DATA_DIR="$DATA_DIR" \
    "$MOSS_BIN" server --host 127.0.0.1 --port "$PORT" --workers "$WORKERS" \
    > "$OUT/server_${HOST_TAG}.log" 2>&1 &
  SRV_PID=$!
  trap 'kill "$SRV_PID" 2>/dev/null || true' EXIT

  ok=0
  for _ in $(seq 1 60); do
    if ! kill -0 "$SRV_PID" 2>/dev/null; then break; fi
    if "$PY" - "$PORT" <<'PY' >/dev/null 2>&1
import sys, urllib.request
urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/api/v1/health", timeout=2).read()
PY
    then ok=1; break; fi
    sleep 1
  done
  if [ "$ok" != "1" ]; then
    echo "服务未就绪，日志尾部：" >&2
    tail -40 "$OUT/server_${HOST_TAG}.log" >&2 || true
    exit 1
  fi
  echo "health ok (pid=$SRV_PID)"

  echo "== bench_http =="
  "$PY" "$HERE/bench_http.py" \
    --url "http://127.0.0.1:$PORT" --expected "$EXPECTED" \
    --concurrency "$CONCURRENCY" --duration "$DURATION" \
    --json-out "$OUT/http_${HOST_TAG}.json"
fi

echo "== done: $OUT =="
ls -1 "$OUT"
