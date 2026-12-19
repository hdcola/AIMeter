#!/usr/bin/env bash
# POC-10: GET /model_group/info 与 safety_reserve 估算 (docs/poc-plan.md §3.2)
set -uo pipefail
cd "$(dirname "$0")/../../.."
source dev/scripts/lib.sh

step() { echo; echo "== $1 =="; }
info() { echo "  INFO  $1"; }

echo "POC-10 GET /model_group/info 与 safety_reserve 估算 (target=$LL)"

step "1. 调用 GET /model_group/info"
r=$(curl -s -w '\n%{http_code}' "$LL/model_group/info" -H "Authorization: Bearer $MK")
code=$(tail -1 <<<"$r"); body=$(sed '$d' <<<"$r")
assert_eq "GET /model_group/info HTTP 200" 200 "$code"
info "top-level keys: $(jq -r 'keys | join(", ")' <<<"$body")"
info "model_groups: $(jq -r '[.data[]?.model_group] | join(", ")' <<<"$body")"

step "2. 计算每个开放模型的单请求最坏成本与并发 2 的 safety_reserve"
jq -r '.data[] | [
  .model_group,
  (.max_input_tokens // 0),
  (.max_output_tokens // 0),
  (.input_cost_per_token // 0),
  (.output_cost_per_token // 0)
] | @tsv' <<<"$body" | while IFS=$'\t' read -r mg mi mo ic oc; do
  worst=$(awk -v mi="$mi" -v mo="$mo" -v ic="$ic" -v oc="$oc" 'BEGIN{printf "%.6f", mi*ic + mo*oc}')
  reserve=$(awk -v w="$worst" 'BEGIN{printf "%.6f", w*2}')
  info "$mg: max_in=$mi max_out=$mo in_cost=$ic out_cost=$oc -> worst=\$$worst, reserve(x2)=\$$reserve"
done

pro_worst=$(jq -r '.data[] | select(.model_group=="fake-pro") | ((.max_input_tokens // 0)*(.input_cost_per_token // 0) + (.max_output_tokens // 0)*(.output_cost_per_token // 0))' <<<"$body")
if [ -n "$pro_worst" ]; then
  assert_near "fake-pro worst-case single request = \$1.52" 1.52 "$pro_worst" 1e-6
  pro_res=$(awk -v w="$pro_worst" 'BEGIN{print w*2}')
  assert_near "fake-pro safety_reserve (concurrency=2) = \$3.04" 3.04 "$pro_res" 1e-6
else
  bad "fake-pro present in /model_group/info" "not found"
fi

summary
