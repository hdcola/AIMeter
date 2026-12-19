#!/usr/bin/env bash
# POC-08: GET /key/list 按 user_id 过滤与去重标识 (docs/poc-plan.md §3.2)
set -uo pipefail
cd "$(dirname "$0")/../../.."
source dev/scripts/lib.sh

step() { echo; echo "== $1 =="; }
info() { echo "  INFO  $1"; }

USER_ID="test-poc-08-$(date +%s)-$$"
OTHER_USER="test-poc-08-other-$(date +%s)-$$"
cleanup() {
  if [ "${KEEP_DATA:-0}" = "1" ]; then
    info "KEEP_DATA=1: 保留临时用户 $USER_ID / $OTHER_USER"
  else
    admin POST /user/delete "{\"user_ids\":[\"$USER_ID\",\"$OTHER_USER\"]}" >/dev/null 2>&1 || true
    info "已清理临时用户 $USER_ID / $OTHER_USER"
  fi
}
trap cleanup EXIT

echo "POC-08 GET /key/list 按 user_id 过滤与去重标识 (target=$LL, user=$USER_ID)"

step "1. 创建两个用户，给主用户生成 2 个 key，给另一用户生成 1 个干扰 key"
admin POST /user/new "{\"user_id\":\"$USER_ID\",\"user_role\":\"internal_user_viewer\",\"max_budget\":10,\"auto_create_key\":false}" >/dev/null
admin POST /user/new "{\"user_id\":\"$OTHER_USER\",\"user_role\":\"internal_user_viewer\",\"max_budget\":10,\"auto_create_key\":false}" >/dev/null

g1=$(admin POST /key/generate "{\"user_id\":\"$USER_ID\",\"key_alias\":\"poc08-k1\"}")
g2=$(admin POST /key/generate "{\"user_id\":\"$USER_ID\",\"key_alias\":\"poc08-k2\"}")
admin POST /key/generate "{\"user_id\":\"$OTHER_USER\",\"key_alias\":\"poc08-other\"}" >/dev/null

info "key/generate top-level keys: $(jq -r 'keys | join(", ")' <<<"$g1")"
t1=$(jq -r '.token // empty' <<<"$g1")
t2=$(jq -r '.token // empty' <<<"$g2")
info "k1 token(hash) prefix=${t1:0:12}... k2 token(hash) prefix=${t2:0:12}..."
[ -n "$t1" ] && [ -n "$t2" ] && ok "key/generate returns token hash" || bad "key/generate returns token hash" "token field empty"

step "2. 查询 GET /key/list?user_id=$USER_ID (默认精简)"
r1=$(curl -s -w '\n%{http_code}' "$LL/key/list?user_id=$USER_ID" -H "Authorization: Bearer $MK")
c1=$(tail -1 <<<"$r1"); b1=$(sed '$d' <<<"$r1")
assert_eq "GET /key/list HTTP 200" 200 "$c1"
info "top-level keys: $(jq -r 'keys | join(", ")' <<<"$b1")"
info "keys array sample: $(jq -c '.keys' <<<"$b1")"
cnt1=$(jq '.keys | length' <<<"$b1")
assert_eq "exact user_id filter returns 2 keys" 2 "$cnt1"

step "3. 查询 GET /key/list?user_id=$USER_ID&return_full_object=true 核对去重标识"
r2=$(curl -s -w '\n%{http_code}' "$LL/key/list?user_id=$USER_ID&return_full_object=true" -H "Authorization: Bearer $MK")
c2=$(tail -1 <<<"$r2"); b2=$(sed '$d' <<<"$r2")
assert_eq "GET /key/list full HTTP 200" 200 "$c2"
info "full key item keys: $(jq -r '.keys[0] | keys | join(", ")' <<<"$b2")"
info "full key aliases: $(jq -c '[.keys[].key_alias]' <<<"$b2")"
found1=$(jq -r --arg t "$t1" '[.keys[] | select(.token==$t)] | length' <<<"$b2")
found2=$(jq -r --arg t "$t2" '[.keys[] | select(.token==$t)] | length' <<<"$b2")
[ "$found1" = "1" ] && [ "$found2" = "1" ] && ok "token hash matches between /key/generate and /key/list" || bad "token hash match" "found1=$found1 found2=$found2"

summary
