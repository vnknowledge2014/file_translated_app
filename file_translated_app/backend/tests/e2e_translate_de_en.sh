#!/bin/bash
# Multilingual Pipeline E2E Test (GAP v2.0.1 Native + Binary)
# Tests a non-Japanese language pair (German -> English)
# to verify Model Router and processing pipeline.

set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BACKEND_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
TOKEN="${INFITRANS_TOKEN:-}"

echo -e "Starting Multilingual E2E Test (DE -> EN)...\n"

# 1. Authenticate via GraphQL walletChallenge + walletVerify (or use INFITRANS_TOKEN)
echo "1. Authenticating via GAP /graphql..."
if [ -z "$TOKEN" ]; then
    TOKEN=$(python3 - "$BASE_URL" "$BACKEND_DIR" << 'PY'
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
    "walletVerify(walletAddress: $addr, signature: $sig, nonce: $nonce) { access_token } }",
    {"addr": wallet_addr, "sig": sig_hex, "nonce": ch["nonce"]},
)["data"]["walletVerify"]
print(vr["access_token"])
PY
    )
fi

if [ -z "$TOKEN" ]; then
    echo "❌ Failed to get auth token"
    exit 1
fi

# 2. Create a test German file
echo "2. Creating test document..."
cat << 'EOF' > /tmp/test_de.txt
Willkommen beim System.
Bitte geben Sie Ihr Passwort ein.
Der Vorgang wurde erfolgreich abgeschlossen.
EOF

# 3. Upload file with DE->EN settings (retained streaming binary endpoint)
echo "3. Uploading file for translation (DE -> EN)..."
UPLOAD_RESP=$(curl -s -X POST "$BASE_URL/api/upload" \
    -H "Authorization: Bearer $TOKEN" \
    -F "file=@/tmp/test_de.txt;filename=test_de.txt" \
    -F "source_lang=de" \
    -F "target_lang=en" \
    -F "domain=general")

JOB_ID=$(echo "$UPLOAD_RESP" | python3 -c "import json,sys; print(json.load(sys.stdin).get('job_id',''))" 2>/dev/null)

if [ -z "$JOB_ID" ]; then
    echo "❌ Failed to upload file"
    echo "Response: $UPLOAD_RESP"
    exit 1
fi

echo "✅ Uploaded! Job ID: $JOB_ID"

# 4. Poll job status via GraphQL until completed
echo "4. Waiting for translation to complete..."
STATUS=""
for i in {1..30}; do
    JOB_RESP=$(curl -s -X POST "$BASE_URL/graphql" \
        -H "Content-Type: application/json" \
        -H "Authorization: Bearer $TOKEN" \
        -d "{\"query\":\"query(\$id: String!) { job(jobId: \$id) { id status progress } }\",\"variables\":{\"id\":\"$JOB_ID\"}}")
    STATUS=$(echo "$JOB_RESP" | python3 -c "import json,sys; print((json.load(sys.stdin).get('data',{}).get('job') or {}).get('status',''))" 2>/dev/null)

    echo -ne "\r   Status: $STATUS ($i/30)"

    if [ "$STATUS" = "completed" ]; then
        echo -e "\n✅ Translation completed!"
        break
    elif [ "$STATUS" = "failed" ]; then
        echo -e "\n❌ Translation failed!"
        echo "Response: $JOB_RESP"
        exit 1
    fi

    sleep 2
done

if [ "$STATUS" != "completed" ]; then
    echo -e "\n❌ Timeout waiting for translation."
    exit 1
fi

# 5. Download and verify (retained streaming binary endpoint)
echo "5. Downloading translated file..."
curl -s -o "/tmp/test_en.txt" "$BASE_URL/api/download/$JOB_ID" -H "Authorization: Bearer $TOKEN"

echo "6. Output preview:"
echo "-----------------------------------"
cat /tmp/test_en.txt
echo "-----------------------------------"

echo -e "\n🎉 E2E Test DE->EN passed!"
exit 0
