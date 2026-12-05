#!/usr/bin/env bash
# Acceptance checks V1-V4 from docs/dev-environment.md section 6.
# Requires: curl, jq, python3, docker compose (for V1). Exit code != 0 on any failure.
set -uo pipefail
cd "$(dirname "$0")/../.."
source dev/scripts/lib.sh

RUN_ID="$(date +%s)"
USER_ID="test-v4-$RUN_ID"
trap 'admin POST /user/delete "{\"user_ids\":[\"$USER_ID\"]}" >/dev/null 2>&1' EXIT

echo "V1 服务启动与健康"
for svc in litellm fakellm postgres-litellm postgres-aimeter; do
  st=$(docker compose ps --format '{{.Health}}' "$svc" 2>/dev/null)
  assert_eq "V1 $svc healthy" healthy "$st"
done
assert_eq "V1 liveliness 200" 200 "$(curl -s -o /dev/null -w '%{http_code}' "$LL/health/liveliness")"
assert_eq "V1 readiness db connected" connected "$(curl -s "$LL/health/readiness" | jq -r .db)"

echo "V2 FakeLLM 行为（绕过 LiteLLM）"
# "hello world hello world [fake:out=50]" = 37 chars -> ceil(37/4) = 10
r=$(chat "$FK" none fake-small "hello world hello world [fake:out=50]"); body=$(sed '$d' <<<"$r")
assert_eq "V2 completion_tokens=50" 50 "$(jq -r .usage.completion_tokens <<<"$body")"
assert_eq "V2 prompt_tokens=ceil(chars/4)" 10 "$(jq -r .usage.prompt_tokens <<<"$body")"
assert_eq "V2 total_tokens" 60 "$(jq -r .usage.total_tokens <<<"$body")"
assert_eq "V2 error=503" 503 "$(chat "$FK" none fake-small 'x [fake:error=503]' | tail -1)"
t0=$(date +%s%N); chat "$FK" none fake-small 'x [fake:delay=1000]' >/dev/null; t1=$(date +%s%N)
[ $(( (t1-t0)/1000000 )) -ge 1000 ] && ok "V2 delay>=1s" || bad "V2 delay>=1s" "took $(( (t1-t0)/1000000 ))ms"
sse=$(curl -s -N "$FK/v1/chat/completions" -H 'content-type: application/json' \
  -d '{"model":"fake-small","stream":true,"stream_options":{"include_usage":true},"messages":[{"role":"user","content":"hi [fake:out=7]"}]}')
assert_eq "V2 stream ends with [DONE]" "data: [DONE]" "$(grep '^data:' <<<"$sse" | tail -1)"
assert_eq "V2 stream usage chunk" 7 "$(grep '^data: {' <<<"$sse" | sed 's/^data: //' | jq -s '[.[]|select(.usage)|.usage.completion_tokens]|last')"

echo "V3 LiteLLM 能列出模型"
assert_eq "V3 models" "fake-pro,fake-small" "$(admin GET /v1/models | jq -r '[.data[].id]|sort|join(",")')"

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
