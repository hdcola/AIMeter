#!/usr/bin/env bash
# POC-11: 受限管理 key (allowed_routes) 替代 master key (docs/poc-plan.md §3.2)
set -uo pipefail
cd "$(dirname "$0")/../../.."
source dev/scripts/lib.sh

step() { echo; echo "== $1 =="; }
info() { echo "  INFO  $1"; }
warn() { WARN=$((WARN+1)); RESULTS+=("WARN  $1"); echo "  ⚠ WARN  $1"; }
WARN=0

ADMIN_USER="test-poc-11-adm-$(date +%s)-$$"
TARGET_USER="test-poc-11-tgt-$(date +%s)-$$"
cleanup() {
  if [ "${KEEP_DATA:-0}" = "1" ]; then
    info "KEEP_DATA=1: 保留临时用户 $ADMIN_USER / $TARGET_USER"
  else
    admin POST /user/delete "{\"user_ids\":[\"$ADMIN_USER\",\"$TARGET_USER\"]}" >/dev/null 2>&1 || true
    info "已清理临时用户 $ADMIN_USER / $TARGET_USER"
  fi
}
trap cleanup EXIT

ROUTES='["/user/new","/user/update","/v2/user/info","/user/list","/key/generate","/key/list","/key/delete","/user/daily/activity","/model_group/info"]'

echo "POC-11 受限管理 key (allowed_routes) 替代 master key (target=$LL)"

step "1. 创建 proxy_admin_viewer/proxy_admin? 先用 internal_user_viewer + allowed_routes 生成受限 key"
admin POST /user/new "{\"user_id\":\"$ADMIN_USER\",\"user_role\":\"proxy_admin\",\"auto_create_key\":false}" >/dev/null
kresp=$(admin POST /key/generate "{\"user_id\":\"$ADMIN_USER\",\"key_alias\":\"poc11-restricted-admin\",\"allowed_routes\":$ROUTES}")
RKEY=$(jq -r '.key // empty' <<<"$kresp")
if [ -z "$RKEY" ]; then
  bad "create restricted admin key" "$(jq -c . <<<"$kresp" | cut -c1-200)"
  summary
  exit 1
fi
ok "created restricted admin key"
info "allowed_routes=$(jq -c '.allowed_routes // null' <<<"$kresp")"

call_r() {
  local label="$1" method="$2" path="$3" data="${4:-}"
  local r code
  if [ -n "$data" ]; then
    r=$(curl -s -w '\n%{http_code}' -X "$method" "$LL$path" -H "Authorization: Bearer $RKEY" -H 'content-type: application/json' -d "$data")
  else
    r=$(curl -s -w '\n%{http_code}' -X "$method" "$LL$path" -H "Authorization: Bearer $RKEY")
  fi
  code=$(tail -1 <<<"$r")
  info "$label -> HTTP $code"
  echo "$code"
}

step "2. 验证授权范围内的管理接口"
c=$(call_r "POST /user/new" POST /user/new "{\"user_id\":\"$TARGET_USER\",\"user_role\":\"internal_user_viewer\",\"max_budget\":10,\"auto_create_key\":false}" | tail -1)
[ "$c" = "200" ] && ok "restricted key POST /user/new" || bad "restricted key POST /user/new" "HTTP $c"

c=$(call_r "POST /user/update" POST /user/update "{\"user_id\":\"$TARGET_USER\",\"max_budget\":5}" | tail -1)
[ "$c" = "200" ] && ok "restricted key POST /user/update" || bad "restricted key POST /user/update" "HTTP $c"

c=$(call_r "GET /v2/user/info" GET "/v2/user/info?user_id=$TARGET_USER" | tail -1)
[ "$c" = "200" ] && ok "restricted key GET /v2/user/info" || bad "restricted key GET /v2/user/info" "HTTP $c"

c=$(call_r "GET /user/list" GET "/user/list?page=1&page_size=5" | tail -1)
[ "$c" = "200" ] && ok "restricted key GET /user/list" || bad "restricted key GET /user/list" "HTTP $c"

c=$(call_r "POST /key/generate" POST /key/generate "{\"user_id\":\"$TARGET_USER\"}" | tail -1)
[ "$c" = "200" ] && ok "restricted key POST /key/generate" || bad "restricted key POST /key/generate" "HTTP $c"

c=$(call_r "GET /key/list" GET "/key/list?user_id=$TARGET_USER" | tail -1)
[ "$c" = "200" ] && ok "restricted key GET /key/list" || bad "restricted key GET /key/list" "HTTP $c"

SD=$(python3 -c 'import datetime; print((datetime.datetime.now(datetime.timezone.utc)-datetime.timedelta(days=1)).strftime("%Y-%m-%d"))')
ED=$(python3 -c 'import datetime; print(datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d"))')
c=$(call_r "GET /user/daily/activity" GET "/user/daily/activity?user_id=$TARGET_USER&start_date=$SD&end_date=$ED" | tail -1)
[ "$c" = "200" ] && ok "restricted key GET /user/daily/activity" || bad "restricted key GET /user/daily/activity" "HTTP $c"

c=$(call_r "GET /model_group/info" GET "/model_group/info" | tail -1)
[ "$c" = "200" ] && ok "restricted key GET /model_group/info" || bad "restricted key GET /model_group/info" "HTTP $c"

step "3. 验证未授权路由被拒绝 (/v1/chat/completions 与 /user/delete)"
c_chat=$(chat "$LL" "$RKEY" fake-small "should be blocked" | tail -1)
info "POST /v1/chat/completions -> HTTP $c_chat"
[ "$c_chat" -ge 400 ] && ok "restricted key blocked from /v1/chat/completions (HTTP $c_chat)" || bad "restricted key blocked from /v1/chat/completions" "got HTTP $c_chat"

c_del=$(call_r "POST /user/delete" POST /user/delete "{\"user_ids\":[\"$TARGET_USER\"]}" | tail -1)
[ "$c_del" -ge 400 ] && ok "restricted key blocked from /user/delete (HTTP $c_del)" || bad "restricted key blocked from /user/delete" "got HTTP $c_del"

echo "  WARN=$WARN"
summary
