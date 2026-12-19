#!/usr/bin/env bash
# POC-04b: 验证单 key 级 max_parallel_requests 是否生效 & 排查用户级未拦截原因
# Usage: ./dev/scripts/poc/poc-04b.sh  (set KEEP_DATA=1 to keep test users for inspection)
set -uo pipefail
cd "$(dirname "$0")/../../.."
source dev/scripts/lib.sh

step() { echo; echo "== $1 =="; }
info() { echo "  INFO  $1"; }
warn() { WARN=$((WARN+1)); RESULTS+=("WARN  $1"); echo "  ⚠ WARN  $1"; }
WARN=0

RUN_ID="$(date +%s)-$$"
USER_A="test-poc-04b-a-$RUN_ID"
USER_B="test-poc-04b-b-$RUN_ID"
TMPDIR_POC=$(mktemp -d)
cleanup() {
  rm -rf "$TMPDIR_POC"
  if [ "${KEEP_DATA:-0}" = "1" ]; then
    info "KEEP_DATA=1: 保留临时用户 $USER_A / $USER_B"
  else
    admin POST /user/delete "{\"user_ids\":[\"$USER_A\"]}" >/dev/null 2>&1 || true
    admin POST /user/delete "{\"user_ids\":[\"$USER_B\"]}" >/dev/null 2>&1 || true
    info "已清理临时用户 $USER_A / $USER_B"
  fi
}
trap cleanup EXIT

fire_batch() {
  local prefix="$1"
  shift
  local labels=("$@")
  local t_batch_start t_batch_end total_ms
  t_batch_start=$(date +%s%N)
  local pids=()
  for pair in "${labels[@]}"; do
    local label="${pair%%:*}"
    local key="${pair#*:}"
    (
      local t0 t1 ms r code body msg
      t0=$(date +%s%N)
      r=$(chat "$LL" "$key" fake-small "parallel $label [fake:delay=3000] [fake:out=10]")
      t1=$(date +%s%N)
      ms=$(( (t1 - t0) / 1000000 ))
      code=$(tail -1 <<<"$r"); body=$(sed '$d' <<<"$r")
      msg=$(jq -r '(.error.message // .detail // "") | tostring' <<<"$body" 2>/dev/null | tr '\n' ' ' | cut -c1-140)
      echo "$label|$code|${ms}ms|$msg" > "$TMPDIR_POC/${prefix}_${label}.out"
    ) &
    pids+=($!)
  done
  for p in "${pids[@]}"; do wait "$p"; done
  t_batch_end=$(date +%s%N)
  total_ms=$(( (t_batch_end - t_batch_start) / 1000000 ))

  local ok_c=0 rej_c=0 slow_c=0
  for pair in "${labels[@]}"; do
    local label="${pair%%:*}"
    local line code ms
    line=$(cat "$TMPDIR_POC/${prefix}_${label}.out")
    echo "  RESP  $line"
    code=$(cut -d'|' -f2 <<<"$line")
    ms=$(cut -d'|' -f3 <<<"$line" | sed 's/ms//')
    if [ "$code" = "200" ]; then
      ok_c=$((ok_c+1))
      [ "$ms" -ge 5000 ] && slow_c=$((slow_c+1))
    else
      rej_c=$((rej_c+1))
    fi
  done
  info "batch=$prefix total=${total_ms}ms | 200=$ok_c rejected=$rej_c queued_>=5s=$slow_c"
  echo "$ok_c|$rej_c|$slow_c|$total_ms" > "$TMPDIR_POC/${prefix}.summary"
}

echo "POC-04b 单 key 级 max_parallel_requests 验证与排查 (target=$LL)"

step "场景 A: 单 key 设 max_parallel_requests=2（不设用户级限制），并发发 4 个 [fake:delay=3000]"
admin POST /user/new "{\"user_id\":\"$USER_A\",\"user_role\":\"internal_user_viewer\",\"max_budget\":10,\"auto_create_key\":false}" >/dev/null
ka_resp=$(admin POST /key/generate "{\"user_id\":\"$USER_A\",\"key_alias\":\"poc04b-single-k\",\"max_parallel_requests\":2}")
KEY_A=$(jq -r .key <<<"$ka_resp")
TOK_A=$(jq -r .token <<<"$ka_resp")
info "key/generate max_parallel_requests=$(jq -r '.max_parallel_requests // "null"' <<<"$ka_resp")"
ki_a=$(admin GET "/key/info?key=$TOK_A")
info "key/info .info.max_parallel_requests=$(jq -r '.info.max_parallel_requests // "null"' <<<"$ki_a")"

fire_batch "A" "K1:$KEY_A" "K2:$KEY_A" "K3:$KEY_A" "K4:$KEY_A"
IFS='|' read -r ok_a rej_a slow_a tot_a < "$TMPDIR_POC/A.summary"
if [ "$rej_a" -ge 2 ]; then
  ok "Scene A: single-key max_parallel_requests=2 rejected $rej_a/4"
elif [ "$slow_a" -ge 2 ]; then
  ok "Scene A: single-key max_parallel_requests=2 queued ($slow_a >=5s, total=${tot_a}ms)"
else
  bad "Scene A: single-key max_parallel_requests=2" "not enforced (200=$ok_a, rejected=$rej_a, queued_>=5s=$slow_a, total=${tot_a}ms)"
fi

step "场景 B: 同用户 (user max_parallel_requests=2) 下 2 个 key，各设 max_parallel_requests=1，每 key 发 2 并发（共 4）"
admin POST /user/new "{\"user_id\":\"$USER_B\",\"user_role\":\"internal_user_viewer\",\"max_budget\":10,\"max_parallel_requests\":2,\"auto_create_key\":false}" >/dev/null
kb1_resp=$(admin POST /key/generate "{\"user_id\":\"$USER_B\",\"key_alias\":\"poc04b-b1\",\"max_parallel_requests\":1}")
kb2_resp=$(admin POST /key/generate "{\"user_id\":\"$USER_B\",\"key_alias\":\"poc04b-b2\",\"max_parallel_requests\":1}")
KEY_B1=$(jq -r .key <<<"$kb1_resp")
KEY_B2=$(jq -r .key <<<"$kb2_resp")
info "key B1 max_parallel_requests=$(jq -r '.max_parallel_requests // "null"' <<<"$kb1_resp") | key B2 max_parallel_requests=$(jq -r '.max_parallel_requests // "null"' <<<"$kb2_resp")"

fire_batch "B" "B1_1:$KEY_B1" "B1_2:$KEY_B1" "B2_1:$KEY_B2" "B2_2:$KEY_B2"
IFS='|' read -r ok_b rej_b slow_b tot_b < "$TMPDIR_POC/B.summary"
if [ "$rej_b" -ge 2 ]; then
  ok "Scene B: per-key max_parallel_requests=1 rejected $rej_b/4"
elif [ "$slow_b" -ge 2 ]; then
  ok "Scene B: per-key max_parallel_requests=1 queued ($slow_b >=5s, total=${tot_b}ms)"
else
  bad "Scene B: per-key max_parallel_requests=1" "not enforced (200=$ok_b, rejected=$rej_b, queued_>=5s=$slow_b, total=${tot_b}ms)"
fi

step "场景 C: 字段写入与生效条件快速排查"
ui_b=$(admin GET "/v2/user/info?user_id=$USER_B")
ul_b=$(admin GET "/user/list?user_ids=$USER_B")
info "/v2/user/info has max_parallel_requests=$(jq 'has("max_parallel_requests")' <<<"$ui_b")"
info "/user/list item max_parallel_requests=$(jq -r '.users[0].max_parallel_requests // "null"' <<<"$ul_b")"
info "/key/info (B1) .info.max_parallel_requests=$(admin GET "/key/info?key=$(jq -r .token <<<"$kb1_resp")" | jq -r '.info.max_parallel_requests // "null"')"

# Check OpenAPI for max_parallel_requests and redis/parallel hints in litellm container logs
info "recent litellm log matches (parallel|rate_limit|redis|429):"
docker compose logs --tail=200 litellm 2>/dev/null | grep -iE 'parallel|rate.?limit|429|redis' | tail -n 10 | sed 's/^/    /' || true

echo "  WARN=$WARN"
summary
