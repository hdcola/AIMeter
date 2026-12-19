#!/usr/bin/env bash
# POC-01: 预算耗尽拒绝、>= 边界与恢复生效 (docs/poc-plan.md §3.1)
# Usage: ./dev/scripts/poc/poc-01.sh  (set KEEP_DATA=1 to keep test user for inspection)
set -uo pipefail
cd "$(dirname "$0")/../../.."
source dev/scripts/lib.sh

step() { echo; echo "== $1 =="; }
info() { echo "  INFO  $1"; }
warn() { WARN=$((WARN+1)); RESULTS+=("WARN  $1"); echo "  ⚠ WARN  $1"; }
WARN=0

USER_ID="test-poc-01-$(date +%s)-$$"
cleanup() {
  if [ "${KEEP_DATA:-0}" = "1" ]; then
    info "KEEP_DATA=1: 保留临时用户 $USER_ID"
  else
    admin POST /user/delete "{\"user_ids\":[\"$USER_ID\"]}" >/dev/null 2>&1 || true
    info "已清理临时用户 $USER_ID"
  fi
}
trap cleanup EXIT

wait_for_spend_gte() {
  local uid="$1" target="$2" max_wait="${3:-30}" t0 spend
  t0=$(date +%s)
  for _ in $(seq 1 "$max_wait"); do
    spend=$(admin GET "/v2/user/info?user_id=$uid" | jq -r '.user_info.spend // .spend // 0')
    if awk -v s="$spend" -v t="$target" 'BEGIN{exit !(s >= t - 1e-12)}'; then
      echo "$spend $(( $(date +%s) - t0 ))"
      return 0
    fi
    sleep 1
  done
  echo "$spend $(( $(date +%s) - t0 ))"
  return 1
}

echo "POC-01 预算耗尽拒绝、>= 边界与恢复生效 (target=$LL, user=$USER_ID)"

step "1. 创建用户 (max_budget=0, 初始停服态) 并生成 key"
resp=$(admin POST /user/new "{\"user_id\":\"$USER_ID\",\"user_role\":\"internal_user_viewer\",\"max_budget\":0,\"auto_create_key\":false}")
assert_eq "user created" "$USER_ID" "$(jq -r .user_id <<<"$resp")"
KEY=$(admin POST /key/generate "{\"user_id\":\"$USER_ID\"}" | jq -r .key)
[ -n "$KEY" ] && [ "$KEY" != "null" ] && ok "key generated" || bad "key generated" "no key returned"

step "2. 验证 max_budget=0 时调用被拒绝"
r=$(chat "$LL" "$KEY" fake-small "hello [fake:out=10]")
code=$(tail -1 <<<"$r"); body=$(sed '$d' <<<"$r")
info "HTTP=$code msg=$(jq -r '(.error.message // .detail // .) | tostring' <<<"$body" | cut -c1-160)"
[ "$code" -ge 400 ] && ok "max_budget=0 rejected (HTTP $code)" || bad "max_budget=0 rejected" "expected >=400, got $code"

step "3. 上调 max_budget=0.0021 并发起 1 次精确计费 0.0021 的调用"
upd=$(admin POST /user/update "{\"user_id\":\"$USER_ID\",\"max_budget\":0.0021}")
info "user/update max_budget=$(jq -r '.max_budget // .user_info.max_budget // "n/a"' <<<"$upd")"
r=$(chat "$LL" "$KEY" fake-small "$(pad 400 '[fake:out=1000]')")
code=$(tail -1 <<<"$r"); body=$(sed '$d' <<<"$r")
assert_eq "call to reach budget HTTP 200" 200 "$code"
info "usage=$(jq -c .usage <<<"$body")"

read -r spend lag < <(wait_for_spend_gte "$USER_ID" 0.0021 30 || true)
info "spend=$spend (lag=${lag}s)"
assert_near "spend reached 0.0021" 0.0021 "$spend" 1e-9

step "4. 在 spend == max_budget (0.0021) 边界再次调用，判断 >= 还是 >"
r=$(chat "$LL" "$KEY" fake-small "boundary check [fake:out=10]")
bcode=$(tail -1 <<<"$r"); bbody=$(sed '$d' <<<"$r")
info "boundary HTTP=$bcode msg=$(jq -r '(.error.message // .detail // .) | tostring' <<<"$bbody" | cut -c1-180)"
if [ "$bcode" -ge 400 ]; then
  ok "boundary spend==max_budget rejected (判定为 >=)"
else
  warn "boundary spend==max_budget ALLOWED (HTTP $bcode, 判定为 >)"
fi

step "5. 再将 max_budget 设为低于当前 spend (0.001) 确认拒绝"
admin POST /user/update "{\"user_id\":\"$USER_ID\",\"max_budget\":0.001}" >/dev/null
r=$(chat "$LL" "$KEY" fake-small "below budget [fake:out=10]")
code=$(tail -1 <<<"$r"); body=$(sed '$d' <<<"$r")
info "below-budget HTTP=$code msg=$(jq -r '(.error.message // .detail // .) | tostring' <<<"$body" | cut -c1-160)"
[ "$code" -ge 400 ] && ok "spend>max_budget rejected (HTTP $code)" || bad "spend>max_budget rejected" "got HTTP $code"

step "6. 上调 max_budget=10 并立即测试恢复"
t0=$(date +%s)
admin POST /user/update "{\"user_id\":\"$USER_ID\",\"max_budget\":10}" >/dev/null
rec_code=0
for i in $(seq 1 15); do
  r=$(chat "$LL" "$KEY" fake-small "recover [fake:out=10]")
  rec_code=$(tail -1 <<<"$r")
  [ "$rec_code" = "200" ] && break
  sleep 1
done
rec_lag=$(( $(date +%s) - t0 ))
info "recover HTTP=$rec_code (delay=${rec_lag}s)"
assert_eq "recovered after max_budget raised" 200 "$rec_code"

step "7. 检查 /v2/user/info 是否有 blocked 字段"
uinfo=$(admin GET "/v2/user/info?user_id=$USER_ID")
info "has_blocked=$(jq 'has("blocked")' <<<"$uinfo") spend=$(jq -r '.spend // .user_info.spend' <<<"$uinfo") max_budget=$(jq -r '.max_budget // .user_info.max_budget' <<<"$uinfo")"

echo "  WARN=$WARN"
summary
