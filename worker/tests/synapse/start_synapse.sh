#!/usr/bin/env bash
# Start a throwaway Synapse on 127.0.0.1:8008 for the E2EE integration tests.
#
#   python3 -m venv /tmp/synapse-venv && /tmp/synapse-venv/bin/pip install matrix-synapse
#   SYNAPSE_PYTHON=/tmp/synapse-venv/bin/python worker/tests/synapse/start_synapse.sh /tmp/synapse-data
#   export FUCHIKOMA_TEST_HOMESERVER=http://127.0.0.1:8008
#   export FUCHIKOMA_TEST_REGISTRATION_SECRET=local-test-only
#   cd worker && python -m pytest -q tests/test_e2ee_synapse.py
#
# Local test data only: server name "localhost", open shared-secret
# registration and no rate limits. Never expose this server.
set -euo pipefail

DATA="${1:?usage: start_synapse.sh DATA_DIR}"
PY="${SYNAPSE_PYTHON:-python3}"
PORT="${SYNAPSE_PORT:-8008}"
mkdir -p "$DATA"
cd "$DATA"

if [ ! -f homeserver.yaml ]; then
  "$PY" -m synapse.app.homeserver --server-name localhost --config-path homeserver.yaml \
    --generate-config --report-stats=no >/dev/null
  # IPv4 only (some CI/containers have no ::1) and the chosen port.
  sed -i '/^    - ::1$/d; /^registration_shared_secret:/d; s/^    port: 8008$/    port: '"$PORT"'/' homeserver.yaml
  echo >> homeserver.yaml  # the generated file has no trailing newline
  cat >> homeserver.yaml <<'EOF'
registration_shared_secret: "local-test-only"
rc_message: {per_second: 1000, burst_count: 1000}
rc_registration: {per_second: 1000, burst_count: 1000}
rc_login:
  address: {per_second: 1000, burst_count: 1000}
  account: {per_second: 1000, burst_count: 1000}
  failed_attempts: {per_second: 1000, burst_count: 1000}
rc_joins:
  local: {per_second: 1000, burst_count: 1000}
  remote: {per_second: 1000, burst_count: 1000}
rc_key_requests: {per_second: 1000, burst_count: 1000}
rc_invites:
  per_room: {per_second: 1000, burst_count: 1000}
  per_user: {per_second: 1000, burst_count: 1000}
EOF
fi

if curl -fsS --noproxy '*' "http://127.0.0.1:$PORT/_matrix/client/versions" >/dev/null 2>&1; then
  echo "something already answers on 127.0.0.1:$PORT; stop it first" >&2
  exit 1
fi

NO_PROXY="127.0.0.1,localhost" nohup "$PY" -m synapse.app.homeserver -c homeserver.yaml > synapse.out 2>&1 &
PID=$!
for _ in $(seq 60); do
  if ! kill -0 "$PID" 2>/dev/null; then
    break
  fi
  if curl -fsS --noproxy '*' "http://127.0.0.1:$PORT/_matrix/client/versions" >/dev/null 2>&1; then
    echo "$PID" > synapse.pid
    echo "synapse up on 127.0.0.1:$PORT (pid $PID)"
    exit 0
  fi
  sleep 1
done
echo "synapse did not start; see $DATA/synapse.out" >&2
tail -20 synapse.out >&2
exit 1
