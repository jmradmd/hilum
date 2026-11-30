#!/bin/sh
set -eu

APP_PROFILE="${APP_PROFILE:-prod}"
DEMO_MODE="${DEMO_MODE:-live}"
DEMO_SAFE_DIAL="${DEMO_SAFE_DIAL:-0}"
PUBLIC_PATIENT_BASE_URL="${PUBLIC_PATIENT_BASE_URL:-http://localhost:3200}"
export PATIENT_GATEWAY_UPSTREAM="${PATIENT_GATEWAY_UPSTREAM:-http://patient-gateway:8140}"

if [ "$DEMO_SAFE_DIAL" = "1" ] && [ "$APP_PROFILE" != "demo" ]; then
    echo 'FATAL: DEMO_SAFE_DIAL=1 is strictly prohibited outside APP_PROFILE=demo' >&2
    exit 1
fi
case "$DEMO_SAFE_DIAL" in
    0|1) ;;
    *) echo 'FATAL: DEMO_SAFE_DIAL must be 0 or 1' >&2; exit 1 ;;
esac
config=$(jq -cn --arg profile "$APP_PROFILE" --arg mode "$DEMO_MODE" \
    --arg dial "$DEMO_SAFE_DIAL" --arg url "$PUBLIC_PATIENT_BASE_URL" \
    '{APP_PROFILE:$profile,DEMO_MODE:$mode,DEMO_SAFE_DIAL:$dial,PUBLIC_PATIENT_BASE_URL:$url}')
printf 'window.__OPENPACS_PATIENT_CONFIG__ = %s;\n' "$config" > /usr/share/nginx/html/app-env.js
envsubst '${PATIENT_GATEWAY_UPSTREAM}' < /etc/nginx/templates/patient.conf.template > /etc/nginx/conf.d/default.conf
exec nginx -g 'daemon off;'
