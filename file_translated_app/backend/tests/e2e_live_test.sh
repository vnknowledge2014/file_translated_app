#!/bin/bash
# ══════════════════════════════════════════════════════════════
# E2E Live Test Suite — GAP v2.0.1 Native + Binary Streaming
# Requires: Backend running on http://localhost:8000
# ══════════════════════════════════════════════════════════════

set -u

BASE_URL="${BASE_URL:-http://localhost:8000}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BACKEND_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PASS=0
FAIL=0
TOTAL=0
TOKEN="${INFITRANS_TOKEN:-}"

GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[0;33m'
CYAN='\033[0;36m'
NC='\033[0m'

assert_status() {
    local test_name="$1"
    local expected="$2"
    local actual="$3"
    local body="$4"
    TOTAL=$((TOTAL + 1))
    if [ "$actual" = "$expected" ]; then
        echo -e "  ${GREEN}✅ PASS${NC} [$test_name] — HTTP $actual"
        PASS=$((PASS + 1))
    else
        echo -e "  ${RED}❌ FAIL${NC} [$test_name] — Expected HTTP $expected, got $actual"
        echo -e "       Body: ${body:0:200}"
        FAIL=$((FAIL + 1))
    fi
}

wallet_login_gql() {
    python3 - "$BASE_URL" "$BACKEND_DIR" << 'PY'
import importlib.util
import json
import sys
import urllib.request
from pathlib import Path

base_url = sys.argv[1].rstrip("/")
backend_dir = Path(sys.argv[2])
spec = importlib.util.spec_from_file_location(
    "gap_crypto_sh", str(backend_dir / "app" / "agent" / "gap_crypto.py")
)
gc = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(gc)

priv, pub = gc.generate_ed25519_keypair(backend="pure_python")
wallet_addr = gc.b58encode(pub)

def post_gql(query, variables):
    req = urllib.request.Request(
        f"{base_url}/graphql",
        data=json.dumps({"query": query, "variables": variables}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))

ch = post_gql(
    "mutation($addr: String!) { walletChallenge(walletAddress: $addr) { nonce message } }",
    {"addr": wallet_addr},
)["data"]["walletChallenge"]
sig_hex = gc.ed25519_sign(ch["message"].encode("utf-8"), priv).hex()
vr = post_gql(
    "mutation($addr: String!, $sig: String!, $nonce: String!) { "
    "walletVerify(walletAddress: $addr, signature: $sig, nonce: $nonce) { access_token user { id username } } }",
    {"addr": wallet_addr, "sig": sig_hex, "nonce": ch["nonce"]},
)["data"]["walletVerify"]
print(json.dumps({"token": vr["access_token"], "username": vr["user"]["username"]}))
PY
}

echo -e "\n${CYAN}═══════════════════════════════════════════════════════════${NC}"
echo -e "${CYAN}  E2E LIVE TEST SUITE (GAP v2.0.1) — $(date '+%Y-%m-%d %H:%M:%S')${NC}"
echo -e "${CYAN}  Target: $BASE_URL${NC}"
echo -e "${CYAN}═══════════════════════════════════════════════════════════${NC}"

# ── 1. Health Check (W-H6 strict {"status": ...}) ──
echo -e "\n${YELLOW}▸ Phase 1: Health Check (W-H6)${NC}"
RESP=$(curl -s -w "\n%{http_code}" "$BASE_URL/api/health")
HTTP_CODE=$(echo "$RESP" | tail -1)
BODY=$(echo "$RESP" | sed '$d')
assert_status "GET /api/health responds" "200" "$HTTP_CODE" "$BODY"

HEALTH_KEYS=$(echo "$BODY" | python3 -c "import json,sys; d=json.load(sys.stdin); print(','.join(d.keys()) + '|' + str(d.get('status','')))" 2>/dev/null)
TOTAL=$((TOTAL + 1))
if [ "$HEALTH_KEYS" = "status|ok" ]; then
    echo -e "  ${GREEN}✅ PASS${NC} [Health payload strictly {'status': 'ok'}]"
    PASS=$((PASS + 1))
else
    echo -e "  ${RED}❌ FAIL${NC} [Expected 'status|ok', got '$HEALTH_KEYS']"
    FAIL=$((FAIL + 1))
fi

# ── 2. EdDSA JWKS Discovery ──
echo -e "\n${YELLOW}▸ Phase 2: EdDSA JWKS Discovery${NC}"
RESP=$(curl -s -w "\n%{http_code}" "$BASE_URL/.well-known/jwks.json")
HTTP_CODE=$(echo "$RESP" | tail -1)
BODY=$(echo "$RESP" | sed '$d')
assert_status "GET /.well-known/jwks.json" "200" "$HTTP_CODE" "$BODY"

# ── 3. Wallet Auth via GraphQL (walletChallenge + walletVerify) ──
echo -e "\n${YELLOW}▸ Phase 3: Wallet Auth via /graphql${NC}"
LOGIN_USER=""
if [ -z "$TOKEN" ]; then
    AUTH_JSON=$(wallet_login_gql || true)
    TOKEN=$(echo "$AUTH_JSON" | python3 -c "import json,sys; print(json.load(sys.stdin).get('token',''))" 2>/dev/null)
    LOGIN_USER=$(echo "$AUTH_JSON" | python3 -c "import json,sys; print(json.load(sys.stdin).get('username',''))" 2>/dev/null)
fi
TOTAL=$((TOTAL + 1))
if [ -n "$TOKEN" ]; then
    echo -e "  ${GREEN}✅ PASS${NC} [Got EdDSA JWT (${#TOKEN} chars)]"
    PASS=$((PASS + 1))
else
    echo -e "  ${RED}❌ FAIL${NC} [Failed to obtain JWT via GraphQL walletChallenge/walletVerify]"
    FAIL=$((FAIL + 1))
fi

# ── 4. GraphQL me Endpoint ──
echo -e "\n${YELLOW}▸ Phase 4: Authenticated GraphQL me${NC}"
RESP=$(curl -s -w "\n%{http_code}" -X POST "$BASE_URL/graphql" \
    -H "Content-Type: application/json" \
    -H "Authorization: Bearer $TOKEN" \
    -d '{"query":"{ me { id username role plan } }"}')
HTTP_CODE=$(echo "$RESP" | tail -1)
BODY=$(echo "$RESP" | sed '$d')
assert_status "POST /graphql me with valid JWT" "200" "$HTTP_CODE" "$BODY"

# ── 5. Retired JSON REST Endpoints & Zero-MCP Return 404 ──
echo -e "\n${YELLOW}▸ Phase 5: 2B Hard Cutover & Zero-MCP 404${NC}"
for path in /api/jobs /api/auth/me /api/languages /api/domains /api/glossary /api/keys /api/billing/status /api/admin/stats /mcp; do
    RESP=$(curl -s -w "\n%{http_code}" "$BASE_URL$path" -H "Authorization: Bearer $TOKEN")
    HTTP_CODE=$(echo "$RESP" | tail -1)
    assert_status "Retired/disallowed GET $path -> 404" "404" "$HTTP_CODE" ""
done

# ── 6. GraphQL Protected Jobs Query ──
echo -e "\n${YELLOW}▸ Phase 6: GraphQL jobs Auth & Query${NC}"
RESP=$(curl -s -w "\n%{http_code}" -X POST "$BASE_URL/graphql" \
    -H "Content-Type: application/json" \
    -d '{"query":"{ jobs { id status } }"}')
HTTP_CODE=$(echo "$RESP" | tail -1)
assert_status "POST /graphql jobs without token -> 401" "401" "$HTTP_CODE" ""

RESP=$(curl -s -w "\n%{http_code}" -X POST "$BASE_URL/graphql" \
    -H "Content-Type: application/json" \
    -H "Authorization: Bearer $TOKEN" \
    -d '{"query":"{ jobs { id status filename } }"}')
HTTP_CODE=$(echo "$RESP" | tail -1)
BODY=$(echo "$RESP" | sed '$d')
assert_status "POST /graphql jobs with valid token" "200" "$HTTP_CODE" "$BODY"

# ── 7. Binary Upload with & without Auth ──
echo -e "\n${YELLOW}▸ Phase 7: Binary Upload Endpoint${NC}"
echo "Test document content" > /tmp/e2e_test.txt
RESP=$(curl -s -w "\n%{http_code}" -X POST "$BASE_URL/api/upload" \
    -H "Authorization: Bearer $TOKEN" \
    -F "file=@/tmp/e2e_test.txt;filename=test_doc.txt")
HTTP_CODE=$(echo "$RESP" | tail -1)
BODY=$(echo "$RESP" | sed '$d')
assert_status "POST /api/upload with auth" "200" "$HTTP_CODE" "$BODY"

JOB_ID=$(echo "$BODY" | python3 -c "import json,sys; print(json.load(sys.stdin).get('job_id',''))" 2>/dev/null)
TOTAL=$((TOTAL + 1))
if [ -n "$JOB_ID" ]; then
    echo -e "  ${GREEN}✅ PASS${NC} [Got job_id: ${JOB_ID:0:20}...]"
    PASS=$((PASS + 1))
else
    echo -e "  ${RED}❌ FAIL${NC} [No job_id in response]"
    FAIL=$((FAIL + 1))
fi

RESP=$(curl -s -w "\n%{http_code}" -X POST "$BASE_URL/api/upload" \
    -F "file=@/tmp/e2e_test.txt;filename=test_doc.txt")
HTTP_CODE=$(echo "$RESP" | tail -1)
assert_status "POST /api/upload without token -> 401" "401" "$HTTP_CODE" ""

# ── 8. IDOR Isolation on GraphQL job Query ──
echo -e "\n${YELLOW}▸ Phase 8: IDOR Owner Isolation${NC}"
ATK_JSON=$(wallet_login_gql || true)
ATK_TOKEN=$(echo "$ATK_JSON" | python3 -c "import json,sys; print(json.load(sys.stdin).get('token',''))" 2>/dev/null)
if [ -n "$JOB_ID" ] && [ -n "$ATK_TOKEN" ]; then
    RESP=$(curl -s -w "\n%{http_code}" -X POST "$BASE_URL/graphql" \
        -H "Content-Type: application/json" \
        -H "Authorization: Bearer $ATK_TOKEN" \
        -d "{\"query\":\"query(\$id: String!) { job(jobId: \$id) { id } }\",\"variables\":{\"id\":\"$JOB_ID\"}}")
    HTTP_CODE=$(echo "$RESP" | tail -1)
    assert_status "Attacker reading victim job via GraphQL -> 403" "403" "$HTTP_CODE" ""
fi

# ── 9. Invalid/HS256 Token Rejected ──
echo -e "\n${YELLOW}▸ Phase 9: Invalid/Legacy Token Rejected${NC}"
RESP=$(curl -s -w "\n%{http_code}" -X POST "$BASE_URL/graphql" \
    -H "Content-Type: application/json" \
    -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ0ZXN0IiwiZXhwIjoxMDAwMDAwMDAwfQ.invalid" \
    -d '{"query":"{ jobs { id } }"}')
HTTP_CODE=$(echo "$RESP" | tail -1)
assert_status "Invalid/HS256 token rejected -> 401" "401" "$HTTP_CODE" ""

# ── 10. GraphQL Meta & Query.gap.decide ──
echo -e "\n${YELLOW}▸ Phase 10: GraphQL Meta & Query.gap.decide${NC}"
RESP=$(curl -s -w "\n%{http_code}" -X POST "$BASE_URL/graphql" \
    -H "Content-Type: application/json" \
    -d '{"query":"{ languages { source target languages { code } } domains { code name } }"}')
HTTP_CODE=$(echo "$RESP" | tail -1)
BODY=$(echo "$RESP" | sed '$d')
assert_status "POST /graphql languages & domains" "200" "$HTTP_CODE" "$BODY"

RESP=$(curl -s -w "\n%{http_code}" -X POST "$BASE_URL/graphql" \
    -H "Content-Type: application/json" \
    -H "Authorization: Bearer $TOKEN" \
    -d '{"query":"{ gap { decide(input: {state: \"Indemnification clause\", questions: [{key: \"domain\", kind: CHOICE, instructions: \"Domain\", criteria: [{key: \"legal\", description: \"Legal\"}, {key: \"general\", description: \"General\"}]}]}) { status outputTokens answers { key choice } } } }"}')
HTTP_CODE=$(echo "$RESP" | tail -1)
BODY=$(echo "$RESP" | sed '$d')
assert_status "POST /graphql Query.gap.decide" "200" "$HTTP_CODE" "$BODY"

# ── Summary ──
echo -e "\n${CYAN}═══════════════════════════════════════════════════════════${NC}"
echo -e "${CYAN}  E2E RESULTS SUMMARY${NC}"
echo -e "${CYAN}═══════════════════════════════════════════════════════════${NC}"
echo -e "  Total:  $TOTAL"
echo -e "  ${GREEN}Passed: $PASS${NC}"
echo -e "  ${RED}Failed: $FAIL${NC}"

if [ "$FAIL" -eq 0 ]; then
    echo -e "\n  ${GREEN}🎉 ALL TESTS PASSED — PRODUCTION READY${NC}"
    exit 0
else
    echo -e "\n  ${RED}⚠️  SOME TESTS FAILED — REVIEW NEEDED${NC}"
    exit 1
fi
