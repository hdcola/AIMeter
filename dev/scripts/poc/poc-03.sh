#!/usr/bin/env bash
# POC-03: spend 只增不减 & 修改 max_budget 不重置 spend (docs/poc-plan.md §3.1)
set -uo pipefail
cd "$(dirname "$0")/../../.."
source dev/scripts/lib.sh

step() { echo; echo "== $1 =="; }
info() { echo "  INFO  $1"; }

USER_ID="test-poc-03-$(date +%s)-$$"
cleanup() {
  if [ "${KEEP_DATA:-0}" = "1" ]; then
    info "KEEP_DATA=1: 保留临时用户 $USER_ID"
  else
    admin POST /user/delete "{\"user_ids\":[\"$USER_ID\"]}" >/dev/null 2>&1 || true
    info "已清理临时用户 $USER_ID"
  fi
}
trap cleanup EXIT

wait_spend_gt() {
  local prev="$1" t0 spend
  t0=$(date +%s)
  for _ in $(seq 1 30); do
    spend=$(admin GET "/v2/user/info?user_id=$USER_ID" | jq -r '.spend // .user_info.spend // 0')
    awk -v s="$spend" -v p="$prev" 'BEGIN{exit !(s > p)}' && { echo "$spend $(( $(date +%s) - t0 ))"; return 0; }
    sleep 1
  done
  echo "$spend $(( $(date +%s) - t0 ))"; return 1
}

echo "POC-03 spend 只增不减 & 修改 max_budget 不重置 spend (target=$LL, user=$USER_ID)"

step "1. 创建用户（不传 budget_duration）并产生初始消费 0.0021"
resp=$(admin POST /user/new "{\"user_id\":\"$USER_ID\",\"user_role\":\"internal_user_viewer\",\"max_budget\":10,\"auto_create_key\":false}")
assert_eq "user created" "$USER_ID" "$(jq -r .user_id <<<"$resp")"
info "budget_duration=$(jq -r '.budget_duration // "null"' <<<"$resp") budget_reset_at=$(jq -r '.budget_reset_at // "null"' <<<"$resp")"
KEY=$(admin POST /key/generate "{\"user_id\":\"$USER_ID\"}" | jq -r .key)

r=$(chat "$LL" "$KEY" fake-small "$(pad 400 '[fake:out=1000]')")
assert_eq "initial call HTTP 200" 200 "$(tail -1 <<<"$r")"
read -r s1 lag1 < <(wait_spend_gt 0 || true)
info "after call 1: spend=$s1 (lag=${lag1}s)"
assert_near "initial spend=0.0021" 0.0021 "$s1" 1e-9

step "2. 连续修改 max_budget（20 -> 0 -> 5 -> 50），核对 spend 不变"
for b in 20 0 5 50; do
  admin POST /user/update "{\"user_id\":\"$USER_ID\",\"max_budget\":$b}" >/dev/null
  ui=$(admin GET "/v2/user/info?user_id=$USER_ID")
  sb=$(jq -r '.spend // .user_info.spend // 0' <<<"$ui")
  mb=$(jq -r '.max_budget // .user_info.max_budget // "null"' <<<"$ui")
  info "set max_budget=$b -> spend=$sb max_budget=$mb"
  assert_near "spend unchanged after max_budget=$b" "$s1" "$sb" 1e-12
done

step "3. 再发起 1 次确定性消费 0.0002 (fake-small, 0 extra prompt + out=100? using 400 chars + out=100 => 0.0003)"
r=$(chat "$LL" "$KEY" fake-small "$(pad 400 '[fake:out=100]')")
assert_eq "second call HTTP 200" 200 "$(tail -1 <<<"$r")"
read -r s2 lag2 < <(wait_spend_gt "$s1" || true)
info "after call 2: spend=$s2 (expected=0.0024, lag=${lag2}s)"
assert_near "spend monotonically accumulated to 0.0024" 0.0024 "$s2" 1e-9

ui_final=$(admin GET "/v2/user/info?user_id=$USER_ID")
info "final budget_duration=$(jq -r '.budget_duration // "null"' <<<"$ui_final") budget_reset_at=$(jq -r '.budget_reset_at // "null"' <<<"$ui_final")"

summary
