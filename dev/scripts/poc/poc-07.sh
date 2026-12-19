#!/usr/bin/env bash
# POC-07: /v2/user/info 与 /user/list 实际返回字段 (docs/poc-plan.md §3.2)
set -uo pipefail
cd "$(dirname "$0")/../../.."
source dev/scripts/lib.sh

step() { echo; echo "== $1 =="; }
info() { echo "  INFO  $1"; }

USER_ID="test-poc-07-$(date +%s)-$$"
cleanup() {
  if [ "${KEEP_DATA:-0}" = "1" ]; then
    info "KEEP_DATA=1: 保留临时用户 $USER_ID"
  else
    admin POST /user/delete "{\"user_ids\":[\"$USER_ID\"]}" >/dev/null 2>&1 || true
    info "已清理临时用户 $USER_ID"
  fi
}
trap cleanup EXIT

echo "POC-07 /v2/user/info 与 /user/list 实际返回字段 (target=$LL, user=$USER_ID)"

step "1. 创建用户并查询 GET /v2/user/info"
resp=$(admin POST /user/new "{\"user_id\":\"$USER_ID\",\"user_email\":\"${USER_ID}@example.com\",\"user_role\":\"internal_user_viewer\",\"max_budget\":10,\"max_parallel_requests\":2,\"auto_create_key\":false}")
assert_eq "user created" "$USER_ID" "$(jq -r .user_id <<<"$resp")"

r=$(curl -s -w '\n%{http_code}' "$LL/v2/user/info?user_id=$USER_ID" -H "Authorization: Bearer $MK")
code=$(tail -1 <<<"$r"); body=$(sed '$d' <<<"$r")
assert_eq "GET /v2/user/info HTTP 200" 200 "$code"
info "top-level keys: $(jq -r 'keys | join(", ")' <<<"$body")"
info "has blocked=$(jq 'has("blocked")' <<<"$body") has max_parallel_requests=$(jq 'has("max_parallel_requests")' <<<"$body")"
info "sample fields: $(jq -c '{user_id,user_email,user_role,spend,max_budget,max_parallel_requests,budget_duration,budget_reset_at,blocked}' <<<"$body")"

for fld in user_id spend max_budget user_role; do
  jq -e "has(\"$fld\")" <<<"$body" >/dev/null && ok "/v2/user/info has $fld" || bad "/v2/user/info has $fld" "missing"
done

step "2. 查询 GET /user/list?page=1&page_size=20 并核对分页与字段"
rl=$(curl -s -w '\n%{http_code}' "$LL/user/list?page=1&page_size=20" -H "Authorization: Bearer $MK")
lcode=$(tail -1 <<<"$rl"); lbody=$(sed '$d' <<<"$rl")
assert_eq "GET /user/list HTTP 200" 200 "$lcode"
info "top-level keys: $(jq -r 'keys | join(", ")' <<<"$lbody")"
info "pagination: total=$(jq -r '.total // "n/a"' <<<"$lbody") page=$(jq -r '.page // "n/a"' <<<"$lbody") page_size=$(jq -r '.page_size // "n/a"' <<<"$lbody") total_pages=$(jq -r '.total_pages // "n/a"' <<<"$lbody")"

item=$(jq -c --arg u "$USER_ID" '(.users // []) | map(select(.user_id==$u)) | first // empty' <<<"$lbody")
if [ -n "$item" ]; then
  ok "/user/list contains test user"
  info "user item keys: $(jq -r 'keys | join(", ")' <<<"$item")"
  info "user item sample: $(jq -c '{user_id,user_email,user_role,spend,max_budget,max_parallel_requests,budget_duration,blocked}' <<<"$item")"
else
  # Fallback with user_ids filter
  rl2=$(admin GET "/user/list?user_ids=$USER_ID")
  item2=$(jq -c --arg u "$USER_ID" '(.users // []) | map(select(.user_id==$u)) | first // empty' <<<"$rl2")
  [ -n "$item2" ] && ok "/user/list?user_ids= returns test user" || bad "/user/list contains test user" "not found in page 1 or filtered query"
  [ -n "$item2" ] && info "filtered user item keys: $(jq -r 'keys | join(", ")' <<<"$item2")"
fi

summary
