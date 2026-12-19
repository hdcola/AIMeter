#!/usr/bin/env bash
# POC-09: 历史用量端点对比 (09a daily/activity vs 09b aggregated vs 09c user/spend/report)
# docs/poc-plan.md §3.2 (note: current balance/spend uses GET /v2/user/info in POC-07)
set -uo pipefail
cd "$(dirname "$0")/../../.."
source dev/scripts/lib.sh

step() { echo; echo "== $1 =="; }
info() { echo "  INFO  $1"; }
warn() { WARN=$((WARN+1)); RESULTS+=("WARN  $1"); echo "  ⚠ WARN  $1"; }
WARN=0

USER_ID="test-poc-09-$(date +%s)-$$"
cleanup() {
  if [ "${KEEP_DATA:-0}" = "1" ]; then
    info "KEEP_DATA=1: 保留临时用户 $USER_ID"
  else
    admin POST /user/delete "{\"user_ids\":[\"$USER_ID\"]}" >/dev/null 2>&1 || true
    info "已清理临时用户 $USER_ID"
  fi
}
trap cleanup EXIT

echo "POC-09 历史用量端点对比: 09a/09b/09c (target=$LL, user=$USER_ID)"

step "1. 创建用户并分别调用 fake-small 与 fake-pro 产生可区分消费"
admin POST /user/new "{\"user_id\":\"$USER_ID\",\"user_role\":\"internal_user_viewer\",\"max_budget\":50,\"auto_create_key\":false}" >/dev/null
KEY_A=$(admin POST /key/generate "{\"user_id\":\"$USER_ID\",\"key_alias\":\"poc09-a\"}" | jq -r .key)

# fake-small: 400 chars (100 in) + 1000 out = 0.0021
r1=$(chat "$LL" "$KEY_A" fake-small "$(pad 400 '[fake:out=1000]')")
assert_eq "fake-small call HTTP 200" 200 "$(tail -1 <<<"$r1")"
# fake-pro: 400 chars (100 in) + 100 out = 0.001 + 0.003 = 0.0040
r2=$(chat "$LL" "$KEY_A" fake-pro "$(pad 400 '[fake:out=100]')")
assert_eq "fake-pro call HTTP 200" 200 "$(tail -1 <<<"$r2")"
# expected total spend = 0.0061

t0=$(date +%s); spend=0
for _ in $(seq 1 30); do
  spend=$(admin GET "/v2/user/info?user_id=$USER_ID" | jq -r '.spend // .user_info.spend // 0')
  awk -v s="$spend" 'BEGIN{exit !(s >= 0.0061 - 1e-9)}' && break
  sleep 1
done
info "/v2/user/info baseline spend=$spend (expected=0.0061, lag=$(( $(date +%s) - t0 ))s)"

START_DATE=$(python3 -c 'import datetime; print((datetime.datetime.now(datetime.timezone.utc)-datetime.timedelta(days=2)).strftime("%Y-%m-%d"))')
END_DATE=$(python3 -c 'import datetime; print((datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(days=1)).strftime("%Y-%m-%d"))')
info "query window: start_date=$START_DATE end_date=$END_DATE"

step "2. POC-09a: GET /user/daily/activity (Beta, paginated, timezone, include_current_utc_day)"
ra=$(curl -s -w '\n%{http_code}' "$LL/user/daily/activity?user_id=$USER_ID&start_date=$START_DATE&end_date=$END_DATE&timezone=0&page=1&page_size=50" -H "Authorization: Bearer $MK")
ca=$(tail -1 <<<"$ra"); ba=$(sed '$d' <<<"$ra")
assert_eq "09a HTTP 200" 200 "$ca"
info "09a top keys: $(jq -r 'keys | join(", ")' <<<"$ba" 2>/dev/null || echo raw)"
info "09a metadata: $(jq -c '.metadata // null' <<<"$ba" 2>/dev/null)"
info "09a results[0].metrics: $(jq -c '.results[0].metrics // null' <<<"$ba" 2>/dev/null)"
info "09a breakdown keys: $(jq -c '.results[0].breakdown // {} | keys' <<<"$ba" 2>/dev/null)"
info "09a breakdown.models: $(jq -c '.results[0].breakdown.models // null' <<<"$ba" 2>/dev/null | cut -c1-240)"
spend_09a=$(jq -r '[.results[]?.metrics.spend // 0] | add // 0' <<<"$ba" 2>/dev/null || echo 0)
info "09a sum(metrics.spend)=$spend_09a (diff vs /v2/user/info = $(awk -v a="$spend_09a" -v b="$spend" 'BEGIN{printf "%.8f", a-b}'))"

# Test timezone=-480 (UTC+8) and +480 (UTC-8) to observe date bucket shift
tz_utc=$(jq -r '[.results[]?.date] | join(",")' <<<"$ba" 2>/dev/null)
ba_m480=$(admin GET "/user/daily/activity?user_id=$USER_ID&start_date=$START_DATE&end_date=$END_DATE&timezone=-480&page=1&page_size=50")
tz_m480=$(jq -r '[.results[]?.date] | join(",")' <<<"$ba_m480" 2>/dev/null)
ba_p480=$(admin GET "/user/daily/activity?user_id=$USER_ID&start_date=$START_DATE&end_date=$END_DATE&timezone=480&page=1&page_size=50")
tz_p480=$(jq -r '[.results[]?.date] | join(",")' <<<"$ba_p480" 2>/dev/null)
info "09a timezone dates: tz=0 -> [$tz_utc] | tz=-480 -> [$tz_m480] | tz=480 -> [$tz_p480]"

# Test include_current_utc_day param acceptance
rinc=$(curl -s -w '\n%{http_code}' "$LL/user/daily/activity?user_id=$USER_ID&start_date=$START_DATE&end_date=$END_DATE&timezone=480&include_current_utc_day=true" -H "Authorization: Bearer $MK")
info "09a include_current_utc_day=true -> HTTP $(tail -1 <<<"$rinc")"

step "3. POC-09b: GET /user/daily/activity/aggregated (non-Beta label, no pagination)"
rb=$(curl -s -w '\n%{http_code}' "$LL/user/daily/activity/aggregated?user_id=$USER_ID&start_date=$START_DATE&end_date=$END_DATE&timezone=0" -H "Authorization: Bearer $MK")
cb=$(tail -1 <<<"$rb"); bb=$(sed '$d' <<<"$rb")
if [ "$cb" = "200" ]; then
  ok "09b HTTP 200 (exists in v1.108.2)"
  info "09b top keys: $(jq -r 'keys | join(", ")' <<<"$bb")"
  info "09b metadata: $(jq -c '.metadata // null' <<<"$bb")"
  spend_09b=$(jq -r '[.results[]?.metrics.spend // 0] | add // 0' <<<"$bb")
  info "09b sum(metrics.spend)=$spend_09b (diff vs /v2/user/info = $(awk -v a="$spend_09b" -v b="$spend" 'BEGIN{printf "%.8f", a-b}'))"
  info "09b breakdown.models: $(jq -c '.results[0].breakdown.models // null' <<<"$bb" | cut -c1-240)"
else
  warn "09b returned HTTP $cb (body: $(cut -c1-160 <<<"$bb"))"
fi

step "4. POC-09c: GET /user/spend/report (non-Beta, grouped by api_key + model)"
rc=$(curl -s -w '\n%{http_code}' "$LL/user/spend/report?start_date=$START_DATE&end_date=$END_DATE&internal_user_id=$USER_ID" -H "Authorization: Bearer $MK")
cc=$(tail -1 <<<"$rc"); bc=$(sed '$d' <<<"$rc")
if [ "$cc" = "200" ]; then
  ok "09c HTTP 200 (exists in v1.108.2)"
  info "09c response len=$(jq 'length' <<<"$bc") sample=$(jq -c '.' <<<"$bc" | cut -c1-400)"
else
  warn "09c returned HTTP $cc (body: $(cut -c1-160 <<<"$bc"))"
fi

echo "  WARN=$WARN"
summary
