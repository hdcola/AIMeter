#!/usr/bin/env bash
# Standalone V4 check: end-to-end call and exact billing (docs/dev-environment.md section 6).
# Requires: curl, jq, python3, awk. Uses LITELLM_URL / LITELLM_PORT / LITELLM_MASTER_KEY from lib.sh.
# Exit code != 0 on any failure.
set -uo pipefail
cd "$(dirname "$0")/../.."
source dev/scripts/lib.sh

RUN_ID="$(date +%s)"
USER_ID="test-v4-$RUN_ID"
trap 'admin POST /user/delete "{\"user_ids\":[\"$USER_ID\"]}" >/dev/null 2>&1' EXIT

echo "V4 端到端调用与计费精确"
resp=$(admin POST /user/new "{\"user_id\":\"$USER_ID\",\"user_role\":\"internal_user_viewer\",\"max_budget\":10,\"auto_create_key\":false}")
assert_eq "V4 user created" "$USER_ID" "$(jq -r .user_id <<<"$resp")"
[ "$(jq -r .user_id <<<"$resp")" = "$USER_ID" ] || echo "    响应: ${resp:0:300}"
KEY=$(admin POST /key/generate "{\"user_id\":\"$USER_ID\"}" | jq -r .key)
[ -n "$KEY" ] && [ "$KEY" != null ] && ok "V4 key generated" || bad "V4 key generated" "no key"
# 400 chars -> prompt_tokens=100; out=1000 -> 100*1e-6 + 1000*2e-6 = 0.0021
r=$(chat "$LL" "$KEY" fake-small "$(pad 400 '[fake:out=1000]')"); body=$(sed '$d' <<<"$r")
assert_eq "V4 call HTTP 200" 200 "$(tail -1 <<<"$r")"
assert_eq "V4 usage as expected" "100/1000" "$(jq -r '"\(.usage.prompt_tokens)/\(.usage.completion_tokens)"' <<<"$body")"
t0=$(date +%s); spend=0
for _ in $(seq 1 30); do
  spend=$(admin GET "/v2/user/info?user_id=$USER_ID" | jq -r '.user_info.spend // .spend // 0')
  awk -v s="$spend" 'BEGIN{exit !(s>0)}' && break; sleep 1
done
lag=$(( $(date +%s) - t0 ))
assert_near "V4 spend = 0.0021" 0.0021 "$spend" 1e-9
assert_eq "V4 max_budget unchanged" 10 "$(admin GET "/v2/user/info?user_id=$USER_ID" | jq -r '.user_info.max_budget // .max_budget' | awk '{print $1+0}')"
echo "  记账延迟约 ${lag}s（仅记录，不作为失败条件）"

summary
