# Shared helpers for dev-env-check.sh. Sourced, not executed.
MK="${LITELLM_MASTER_KEY:-sk-dev-master-1234}"
LL="${LITELLM_URL:-http://localhost:${LITELLM_PORT:-4000}}"
FK="${FAKELLM_URL:-http://localhost:${FAKELLM_PORT:-9000}}"

PASS=0; FAIL=0; RESULTS=()

# ok <name> / bad <name> <detail>
ok()  { PASS=$((PASS+1)); RESULTS+=("PASS  $1"); echo "  ✓ $1"; }
bad() { FAIL=$((FAIL+1)); RESULTS+=("FAIL  $1  -- $2"); echo "  ✗ $1  -- $2"; }

# assert_eq <name> <expected> <actual>
assert_eq() { [ "$2" = "$3" ] && ok "$1" || bad "$1" "expected '$2', got '$3'"; }

# assert_near <name> <expected> <actual> <tolerance>
assert_near() {
  if awk -v e="$2" -v a="$3" -v t="$4" 'BEGIN{d=e-a; if(d<0)d=-d; exit !(a!="" && d<t)}'; then ok "$1"
  else bad "$1" "expected ~$2 (±$4), got '$3'"; fi
}

# admin <METHOD> <path> [json-body]  — master-key call to LiteLLM
admin() {
  if [ -n "${3:-}" ]; then
    curl -s -X "$1" "$LL$2" -H "Authorization: Bearer $MK" -H 'content-type: application/json' -d "$3"
  else
    curl -s -X "$1" "$LL$2" -H "Authorization: Bearer $MK"
  fi
}

# chat <base_url> <bearer> <model> <content>  — prints body, then HTTP code on last line
chat() {
  jq -n --arg m "$3" --arg c "$4" '{model:$m,messages:[{role:"user",content:$c}]}' |
    curl -s -w '\n%{http_code}' "$1/v1/chat/completions" \
      -H "Authorization: Bearer $2" -H 'content-type: application/json' -d @-
}

# pad <total_chars> <suffix>  — string of exactly total_chars chars ending with suffix
pad() { python3 -c "import sys; n=int(sys.argv[1]); s=sys.argv[2]; print('a'*(n-len(s))+s, end='')" "$1" "$2"; }

summary() {
  echo; echo "==== 汇总 ===="; printf '%s\n' "${RESULTS[@]}"
  echo "通过 $PASS / 失败 $FAIL"
  [ "$FAIL" -eq 0 ]
}
