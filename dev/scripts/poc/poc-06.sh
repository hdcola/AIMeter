#!/usr/bin/env bash
# POC-06: spend 记账延迟分布与浮点舍入边界 (docs/poc-plan.md §3.2)
set -uo pipefail
cd "$(dirname "$0")/../../.."
source dev/scripts/lib.sh

step() { echo; echo "== $1 =="; }
info() { echo "  INFO  $1"; }

USER_ID="test-poc-06-$(date +%s)-$$"
cleanup() {
  if [ "${KEEP_DATA:-0}" = "1" ]; then
    info "KEEP_DATA=1: 保留临时用户 $USER_ID"
  else
    admin POST /user/delete "{\"user_ids\":[\"$USER_ID\"]}" >/dev/null 2>&1 || true
    info "已清理临时用户 $USER_ID"
  fi
}
trap cleanup EXIT

echo "POC-06 spend 记账延迟分布与浮点舍入边界 (target=$LL, user=$USER_ID)"

step "1. 创建用户并生成 key"
resp=$(admin POST /user/new "{\"user_id\":\"$USER_ID\",\"user_role\":\"internal_user_viewer\",\"max_budget\":10,\"auto_create_key\":false}")
assert_eq "user created" "$USER_ID" "$(jq -r .user_id <<<"$resp")"
KEY=$(admin POST /key/generate "{\"user_id\":\"$USER_ID\"}" | jq -r .key)

step "2. 连续 5 次单请求 (每次 0.0021) 测量记账延迟"
lags=()
prev_spend=0
for i in $(seq 1 5); do
  r=$(chat "$LL" "$KEY" fake-small "$(pad 400 '[fake:out=1000]')")
  code=$(tail -1 <<<"$r")
  [ "$code" != "200" ] && bad "call $i HTTP 200" "got $code"
  expected=$(awk -v i="$i" 'BEGIN{printf "%.10f", i * 0.0021}')
  t0=$(date +%s); spend="$prev_spend"
  for _ in $(seq 1 30); do
    spend=$(admin GET "/v2/user/info?user_id=$USER_ID" | jq -r '.spend // .user_info.spend // 0')
    awk -v s="$spend" -v p="$prev_spend" 'BEGIN{exit !(s > p)}' && break
    sleep 1
  done
  lag=$(( $(date +%s) - t0 ))
  lags+=("$lag")
  info "run #$i: spend=$spend (expected=$expected) lag=${lag}s"
  prev_spend="$spend"
done

stats=$(printf '%s\n' "${lags[@]}" | sort -n | awk '
  {a[NR]=$1; s+=$1}
  END {
    min=a[1]; max=a[NR];
    med=a[int((NR+1)/2)];
    printf "min=%ds p50=%ds max=%ds avg=%.1fs", min, med, max, s/NR
  }')
info "single-call lag stats: $stats"
assert_near "after 5 calls total spend=0.0105" 0.0105 "$prev_spend" 1e-8

step "3. 2 并发请求 ([fake:delay=2000], 每次 0.0021) 验证记账不丢失"
chat "$LL" "$KEY" fake-small "$(pad 400 '[fake:delay=2000] [fake:out=1000]')" >/dev/null &
p1=$!
chat "$LL" "$KEY" fake-small "$(pad 400 '[fake:delay=2000] [fake:out=1000]')" >/dev/null &
p2=$!
wait "$p1" "$p2"
t0=$(date +%s); spend="$prev_spend"
for _ in $(seq 1 30); do
  spend=$(admin GET "/v2/user/info?user_id=$USER_ID" | jq -r '.spend // .user_info.spend // 0')
  awk -v s="$spend" 'BEGIN{exit !(s >= 0.0147 - 1e-9)}' && break
  sleep 1
done
clag=$(( $(date +%s) - t0 ))
info "after 2 concurrent calls: spend=$spend (expected=0.0147, lag=${clag}s)"
assert_near "after 2 concurrent calls spend=0.0147" 0.0147 "$spend" 1e-8

step "4. 浮点小数位舍入测试 (max_budget=0.0147000001 vs exact spend)"
admin POST /user/update "{\"user_id\":\"$USER_ID\",\"max_budget\":0.0147000001}" >/dev/null
ui=$(admin GET "/v2/user/info?user_id=$USER_ID")
info "stored max_budget=$(jq -r '.max_budget' <<<"$ui") spend=$(jq -r '.spend' <<<"$ui")"
r=$(chat "$LL" "$KEY" fake-small "epsilon test [fake:out=10]")
info "with max_budget=0.0147000001 HTTP=$(tail -1 <<<"$r")"

summary
