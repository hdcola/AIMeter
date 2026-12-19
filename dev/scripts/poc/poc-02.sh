#!/usr/bin/env bash
# POC-02: 用户级 max_budget 跨多 key 生效 (docs/poc-plan.md §3.1)
set -uo pipefail
cd "$(dirname "$0")/../../.."
source dev/scripts/lib.sh

step() { echo; echo "== $1 =="; }
info() { echo "  INFO  $1"; }

USER_ID="test-poc-02-$(date +%s)-$$"
cleanup() {
  if [ "${KEEP_DATA:-0}" = "1" ]; then
    info "KEEP_DATA=1: 保留临时用户 $USER_ID"
  else
    admin POST /user/delete "{\"user_ids\":[\"$USER_ID\"]}" >/dev/null 2>&1 || true
    info "已清理临时用户 $USER_ID"
  fi
}
trap cleanup EXIT

echo "POC-02 用户级 max_budget 跨多 key 生效 (target=$LL, user=$USER_ID)"

step "1. 创建用户 (max_budget=0.0021) 并生成 key A / key B（均不设 key 级 max_budget）"
resp=$(admin POST /user/new "{\"user_id\":\"$USER_ID\",\"user_role\":\"internal_user_viewer\",\"max_budget\":0.0021,\"auto_create_key\":false}")
assert_eq "user created" "$USER_ID" "$(jq -r .user_id <<<"$resp")"
KEY_A=$(admin POST /key/generate "{\"user_id\":\"$USER_ID\",\"key_alias\":\"poc02-a\"}" | jq -r .key)
KEY_B=$(admin POST /key/generate "{\"user_id\":\"$USER_ID\",\"key_alias\":\"poc02-b\"}" | jq -r .key)
[ -n "$KEY_A" ] && [ "$KEY_A" != "null" ] && [ -n "$KEY_B" ] && [ "$KEY_B" != "null" ] && ok "two keys generated" || bad "two keys generated" "missing key"

step "2. 用 key A 消耗全部预算 0.0021 并等待 spend 落库"
r=$(chat "$LL" "$KEY_A" fake-small "$(pad 400 '[fake:out=1000]')")
code=$(tail -1 <<<"$r"); body=$(sed '$d' <<<"$r")
assert_eq "key A call HTTP 200" 200 "$code"
info "key A usage=$(jq -c .usage <<<"$body")"

t0=$(date +%s); spend=0
for _ in $(seq 1 30); do
  spend=$(admin GET "/v2/user/info?user_id=$USER_ID" | jq -r '.spend // .user_info.spend // 0')
  awk -v s="$spend" 'BEGIN{exit !(s >= 0.0021 - 1e-12)}' && break
  sleep 1
done
info "spend=$spend (lag=$(( $(date +%s) - t0 ))s)"
assert_near "spend reached 0.0021" 0.0021 "$spend" 1e-9

step "3. 分别用 key A 与 key B 调用，验证二者均被用户级预算拒绝"
ra=$(chat "$LL" "$KEY_A" fake-small "check A [fake:out=10]")
ca=$(tail -1 <<<"$ra"); ba=$(sed '$d' <<<"$ra")
info "key A after exhaust HTTP=$ca msg=$(jq -r '(.error.message // .detail // .) | tostring' <<<"$ba" | cut -c1-160)"
[ "$ca" -ge 400 ] && ok "key A rejected after budget exhausted (HTTP $ca)" || bad "key A rejected" "got HTTP $ca"

rb=$(chat "$LL" "$KEY_B" fake-small "check B [fake:out=10]")
cb=$(tail -1 <<<"$rb"); bb=$(sed '$d' <<<"$rb")
info "key B after exhaust HTTP=$cb msg=$(jq -r '(.error.message // .detail // .) | tostring' <<<"$bb" | cut -c1-160)"
[ "$cb" -ge 400 ] && ok "key B rejected by user-level budget (HTTP $cb)" || bad "key B rejected by user-level budget" "got HTTP $cb"

step "4. 最终 /v2/user/info spend 核对"
final_spend=$(admin GET "/v2/user/info?user_id=$USER_ID" | jq -r '.spend // .user_info.spend // 0')
info "final spend=$final_spend"

summary
