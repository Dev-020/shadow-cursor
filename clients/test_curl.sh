#!/usr/bin/env bash
# Quick curl test suite for Shadow Cursor

BASE_URL="http://127.0.0.1:32123"

TOKEN="${SC_BRIDGE_TOKEN:-}"
if [ -z "${TOKEN}" ]; then
  TOKEN_FILE="${LOCALAPPDATA:-$HOME}/ShadowCursor/bridge_token"
  if [ -f "${TOKEN_FILE}" ]; then
    TOKEN="$(tr -d '\r\n' < "${TOKEN_FILE}")"
  fi
fi

if [ -z "${TOKEN}" ]; then
  echo "Error: bridge token not found in SC_BRIDGE_TOKEN or ${LOCALAPPDATA:-$HOME}/ShadowCursor/bridge_token." >&2
  echo "Start Shadow Cursor first or export SC_BRIDGE_TOKEN." >&2
  exit 1
fi

# Pass the auth header through stdin (-K -) so the token does not appear on curl's command line (#159 F12).
curl_auth() {
  printf 'header = "X-Shadow-Token: %s"\n' "${TOKEN}" | curl -s -K - "$@"
}

echo "=== 1. Checking bridge status ==="
curl_auth "${BASE_URL}/status"
echo -e "\n"

echo "=== 2. Showing thinking caption ==="
curl_auth -X POST "${BASE_URL}/caption" \
  -H "Content-Type: application/json" \
  -d '{"text": "AI is analyzing active screen...", "duration": 3.0}'
echo -e "\n"

sleep 1

echo "=== 3. Flying cursor to (750, 400) ==="
curl_auth -X POST "${BASE_URL}/cursor" \
  -H "Content-Type: application/json" \
  -d '{"x": 750, "y": 400, "label": "Review this function definition", "duration": 3.0, "color": "#3B82F6"}'
echo -e "\n"

sleep 3

echo "=== 4. Dropping multi-markers ==="
curl_auth -X POST "${BASE_URL}/cursors" \
  -H "Content-Type: application/json" \
  -d '{
    "markers": [
      {"x": 200, "y": 150, "label": "Step 1", "color": "#10B981"},
      {"x": 450, "y": 300, "label": "Step 2", "color": "#F59E0B"}
    ]
  }'
echo -e "\n"

sleep 3

echo "=== 5. Highlighting a region for 3 seconds ==="
curl_auth -X POST "${BASE_URL}/highlight" \
  -H "Content-Type: application/json" \
  -d '{
    "regions": [
      {"x": 150, "y": 120, "w": 400, "h": 250, "label": "Settings panel"}
    ],
    "duration": 3.0
  }'
echo -e "\n"

sleep 3

echo "=== 6. Clearing overlay ==="
curl_auth -X POST "${BASE_URL}/clear"
echo -e "\n"
