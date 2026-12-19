#!/usr/bin/env bash
# POC-04: 用户级 max_parallel_requests=2 跨多 key 生效 (docs/poc-plan.md §3.1)
set -uo pipefail
cd "$(dirname "$0")/../../.."
source dev/scripts/lib.sh

step() { echo; echo "== $1 =="; }
info() { echo "  INFO  $1"; }

USER_ID="test-poc-04-$(date +%s)-$$"
TMPDIR_POC=$(mktemp -d)
cleanup() {
  rm -rf "$TMPDIR_POC"
  if [ "${KEEP_DATA:-0}" = "1" ]; then
    info "KEEP_DATA=1: 保留临时用户 $USER_ID"
  else
    admin POST /user/delete "{\"user_ids\":[\"$USER_ID\"]}" >/dev/null 2>&1 || true
    info "已清理临时用户 $USER_ID"
  fi
}
trap cleanup EXIT

echo "POC-04 用户级 max_parallel_requests=2 跨多 key 生效 (target=$LL, user=$USER_ID)"

step "1. 创建用户 (max_parallel_requests=2, max_budget=10) 并生成 key A / key B"
resp=$(admin POST /user/new "{\"user_id\":\"$USER_ID\",\"user_role\":\"internal_user_viewer\",\"max_budget\":10,\"max_parallel_requests\":2,\"auto_create_key\":false}")
assert_eq "user created" "$USER_ID" "$(jq -r .user_id <<<"$resp")"
ui=$(admin GET "/v2/user/info?user_id=$USER_ID")
info "user max_parallel_requests=$(jq -r '.max_parallel_requests // "null"' <<<"$ui") rpm_limit=$(jq -r '.rpm_limit // "null"' <<<"$ui")"

KEY_A=$(admin POST /key/generate "{\"user_id\":\"$USER_ID\",\"key_alias\":\"poc04-a\"}" | jq -r .key)
KEY_B=$(admin POST /key/generate "{\"user_id\":\"$USER_ID\",\"key_alias\":\"poc04-b\"}" | jq -r .key)

step "2. 用 key A 发 2 个 + key B 发 2 个（共 4 并发），均带 [fake:delay=3000]"
fire() {
  local label="$1" key="$2" t0 t1 ms code body
  t0=$(date +%s%N)
  local r
  r=$(chat "$LL" "$key" fake-small "parallel $label [fake:delay=3000] [fake:out=10]")
  t1=$(date +%s%N)
  ms=$(( (t1 - t0) / 1000000 ))
  code=$(tail -1 <<<"$r"); body=$(sed '$d' <<<"$r")
  msg=$(jq -r '(.error.message // .detail // "") | tostring' <<<"$body" | tr '\n' ' ' | cut -c1-120)
  echo "$label|$code|${ms}ms|$msg" > "$TMPDIR_POC/$label.out"
}

fire "A1" "$KEY_A" &
fire "A2" "$KEY_A" &
fire "B1" "$KEY_B" &
fire "B2" "$KEY_B" &
wait

ok_count=0; rej_count=0; slow_ok=0
for f in A1 A2 B1 B2; do
  line=$(cat "$TMPDIR_POC/$f.out")
  echo "  RESP  $line"
  code=$(cut -d'|' -f2 <<<"$line")
  ms=$(cut -d'|' -f3 <<<"$line" | sed 's/ms//')
  if [ "$code" = "200" ]; then
    ok_count=$((ok_count+1))
    [ "$ms" -ge 5000 ] && slow_ok=$((slow_ok+1))
  else
    rej_count=$((rej_count+1))
  fi
done

info "summary: 200=$ok_count, rejected=$rej_count, queued_>=5s=$slow_ok"
if [ "$rej_count" -ge 2 ]; then
  ok "user-level max_parallel_requests=2 enforced across keys (rejected $rej_count/4)"
elif [ "$slow_ok" -ge 2 ]; then
  ok "user-level max_parallel_requests=2 enforced via queuing ($slow_ok requests took >=5s)"
else
  bad "user-level max_parallel_requests=2 enforced across keys" "all 4 ran in parallel (200=$ok_count, rejected=$rej_count, queued_>=5s=$slow_ok)"
fi

summary
