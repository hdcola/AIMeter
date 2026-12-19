#!/usr/bin/env bash
# Runner for AIMeter POC verification scripts (POC-01..POC-11; POC-12 is not applicable).
# Usage: ./dev/scripts/poc/run-all.sh [all|p0|p1|01 02 ...]
# Env:   LITELLM_URL, LITELLM_PORT, LITELLM_MASTER_KEY, KEEP_DATA=1
set -uo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"

P0=(01 02 03 04 05)
P1=(06 07 08 09 10 11)

targets=()
if [ "$#" -eq 0 ] || [ "$1" = "all" ]; then
  targets=("${P0[@]}" "${P1[@]}")
elif [ "$1" = "p0" ]; then
  targets=("${P0[@]}")
elif [ "$1" = "p1" ]; then
  targets=("${P1[@]}")
else
  for arg in "$@"; do
    num=$(printf "%02d" "$((10#${arg#poc-}))")
    targets+=("$num")
  done
fi

declare -a NAMES STATUSES DURS
any_fail=0

for id in "${targets[@]}"; do
  script="$DIR/poc-$id.sh"
  if [ ! -x "$script" ]; then
    echo "Missing or non-executable script: $script"
    NAMES+=("POC-$id"); STATUSES+=("MISSING"); DURS+=("0s")
    any_fail=1
    continue
  fi
  echo
  echo "############################################################"
  echo "# Running POC-$id ($script)"
  echo "############################################################"
  t0=$(date +%s)
  if "$script"; then
    st="PASS"
  else
    st="FAIL"
    any_fail=1
  fi
  dur=$(( $(date +%s) - t0 ))
  NAMES+=("POC-$id"); STATUSES+=("$st"); DURS+=("${dur}s")
done

echo
echo "==================== POC 汇总表 ===================="
printf "%-10s %-10s %-8s\n" "ID" "RESULT" "TIME"
printf "%-10s %-10s %-8s\n" "----------" "----------" "--------"
for i in "${!NAMES[@]}"; do
  printf "%-10s %-10s %-8s\n" "${NAMES[$i]}" "${STATUSES[$i]}" "${DURS[$i]}"
done
echo "注：POC-12（多实例预算变更传播延迟）因项目单实例部署，无需执行。"
echo "===================================================="
exit "$any_fail"
