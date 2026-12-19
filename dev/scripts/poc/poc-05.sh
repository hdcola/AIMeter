#!/usr/bin/env bash
# POC-05: internal_user_viewer 权限边界与 allowed_routes 限制 (docs/poc-plan.md §3.1)
set -uo pipefail
cd "$(dirname "$0")/../../.."
source dev/scripts/lib.sh

step() { echo; echo "== $1 =="; }
info() { echo "  INFO  $1"; }
warn() { WARN=$((WARN+1)); RESULTS+=("WARN  $1"); echo "  ⚠ WARN  $1"; }
WARN=0

USER_ID="test-poc-05-$(date +%s)-$$"
EXTRA_USER="test-poc-05-sub-$(date +%s)-$$"
cleanup() {
  if [ "${KEEP_DATA:-0}" = "1" ]; then
    info "KEEP_DATA=1: 保留临时用户 $USER_ID"
  else
    admin POST /user/delete "{\"user_ids\":[\"$USER_ID\"]}" >/dev/null 2>&1 || true
    admin POST /user/delete "{\"user_ids\":[\"$EXTRA_USER\"]}" >/dev/null 2>&1 || true
    info "已清理临时用户 $USER_ID / $EXTRA_USER"
  fi
}
trap cleanup EXIT

probe() {
  local label="$1" key="$2" method="$3" path="$4" data="${5:-}"
  local r code body
  if [ -n "$data" ]; then
    r=$(curl -s -w '\n%{http_code}' -X "$method" "$LL$path" -H "Authorization: Bearer $key" -H 'content-type: application/json' -d "$data")
  else
    r=$(curl -s -w '\n%{http_code}' -X "$method" "$LL$path" -H "Authorization: Bearer $key")
  fi
  code=$(tail -1 <<<"$r"); body=$(sed '$d' <<<"$r")
  local msg
  msg=$(jq -r '(.error.message // .detail // .) | tostring' <<<"$body" 2>/dev/null | tr '\n' ' ' | cut -c1-120)
  info "$label -> HTTP $code | $msg"
  echo "$code"
}

echo "POC-05 internal_user_viewer 权限边界与 allowed_routes 限制 (target=$LL, user=$USER_ID)"

step "1. 创建 internal_user_viewer 用户（不传 password）并生成普通 key"
resp=$(admin POST /user/new "{\"user_id\":\"$USER_ID\",\"user_role\":\"internal_user_viewer\",\"max_budget\":10,\"auto_create_key\":false}")
assert_eq "user created" "$USER_ID" "$(jq -r .user_id <<<"$resp")"
info "user_role=$(jq -r '.user_role // "null"' <<<"$resp")"

KEY_PLAIN=$(admin POST /key/generate "{\"user_id\":\"$USER_ID\",\"key_alias\":\"poc05-plain\"}" | jq -r .key)

step "2. 普通 key 测试模型调用与管理接口拦截"
r=$(chat "$LL" "$KEY_PLAIN" fake-small "hello [fake:out=10]")
code=$(tail -1 <<<"$r")
assert_eq "plain key chat HTTP 200" 200 "$code"

c_gen=$(probe "plain key POST /key/generate" "$KEY_PLAIN" POST /key/generate "{\"user_id\":\"$USER_ID\"}" | tail -1)
[ "$c_gen" -ge 400 ] && ok "plain key blocked from /key/generate (HTTP $c_gen)" || bad "plain key blocked from /key/generate" "got HTTP $c_gen"

c_new=$(probe "plain key POST /user/new" "$KEY_PLAIN" POST /user/new "{\"user_id\":\"$EXTRA_USER\"}" | tail -1)
[ "$c_new" -ge 400 ] && ok "plain key blocked from /user/new (HTTP $c_new)" || bad "plain key blocked from /user/new" "got HTTP $c_new"

c_upd=$(probe "plain key POST /user/update" "$KEY_PLAIN" POST /user/update "{\"user_id\":\"$USER_ID\",\"max_budget\":999}" | tail -1)
[ "$c_upd" -ge 400 ] && ok "plain key blocked from /user/update (HTTP $c_upd)" || bad "plain key blocked from /user/update" "got HTTP $c_upd"

c_info=$(probe "plain key GET /v2/user/info (self)" "$KEY_PLAIN" GET "/v2/user/info?user_id=$USER_ID" | tail -1)
if [ "$c_info" -ge 400 ]; then
  ok "plain key blocked from /v2/user/info (HTTP $c_info)"
else
  warn "plain key can READ /v2/user/info (HTTP $c_info)"
fi

step "3. 测试带 allowed_routes=[\"llm_api_routes\"] 的受限 key"
kresp=$(admin POST /key/generate "{\"user_id\":\"$USER_ID\",\"key_alias\":\"poc05-routes\",\"allowed_routes\":[\"llm_api_routes\"]}")
KEY_ROUTES=$(jq -r '.key // empty' <<<"$kresp")
if [ -z "$KEY_ROUTES" ]; then
  bad "generate key with allowed_routes=['llm_api_routes']" "$(jq -c . <<<"$kresp" | cut -c1-200)"
else
  ok "generate key with allowed_routes=['llm_api_routes']"
  info "stored allowed_routes=$(jq -c '.allowed_routes // null' <<<"$kresp")"
  r=$(chat "$LL" "$KEY_ROUTES" fake-small "hello [fake:out=10]")
  code=$(tail -1 <<<"$r")
  assert_eq "routes key chat HTTP 200" 200 "$code"

  c_rgen=$(probe "routes key POST /key/generate" "$KEY_ROUTES" POST /key/generate "{\"user_id\":\"$USER_ID\"}" | tail -1)
  [ "$c_rgen" -ge 400 ] && ok "routes key blocked from /key/generate (HTTP $c_rgen)" || bad "routes key blocked from /key/generate" "got HTTP $c_rgen"

  c_rinfo=$(probe "routes key GET /v2/user/info (self)" "$KEY_ROUTES" GET "/v2/user/info?user_id=$USER_ID" | tail -1)
  [ "$c_rinfo" -ge 400 ] && ok "routes key blocked from /v2/user/info (HTTP $c_rinfo)" || warn "routes key allowed /v2/user/info (HTTP $c_rinfo)"
fi

step "4. 检查 /ui 登录（未设置 password 的用户）"
c_login=$(curl -s -o /dev/null -w '%{http_code}' -X POST "$LL/login" -H 'content-type: application/x-www-form-urlencoded' -d "username=$USER_ID&password=wrongpassword")
info "POST /login without user password -> HTTP $c_login"
if [ "$c_login" -ge 400 ] || [ "$c_login" = "302" ] || [ "$c_login" = "303" ]; then
  ok "no-password user cannot authenticate via /login (HTTP $c_login)"
else
  warn "POST /login returned unexpected HTTP $c_login"
fi

echo "  WARN=$WARN"
summary
