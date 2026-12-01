#!/bin/sh
set -eu
export RELAY_UPSTREAM="${RELAY_URL:-http://relay:8100}"
export PROVIDER_UPSTREAM="${PROVIDER_URL:-http://provider-agent:8120}"
export NAVIGATOR_UPSTREAM="${NAVIGATOR_URL:-http://navigator-agent:8160}"
export RADIOLOGIST_UPSTREAM="${RADIOLOGIST_URL:-http://radiologist-agent:8110}"
envsubst '${RELAY_UPSTREAM} ${PROVIDER_UPSTREAM} ${NAVIGATOR_UPSTREAM} ${RADIOLOGIST_UPSTREAM}' \
  < /etc/nginx/clinician.conf.template > /etc/nginx/conf.d/default.conf
mode="${DEMO_MODE:-live}"
if [ "${AGENT_RUNTIME:-native}" = "replay" ]; then mode="replay"; fi
config=$(jq -cn --arg profile "${APP_PROFILE:-demo}" --arg mode "$mode" \
  --arg patient "${PUBLIC_PATIENT_BASE_URL:-http://localhost:3200}" \
  '{APP_PROFILE:$profile,DEMO_MODE:$mode,PUBLIC_PATIENT_BASE_URL:$patient}')
printf 'window.__OPENPACS_CLINICIAN_CONFIG__ = %s;\n' "$config" > /usr/share/nginx/html/app-env.js
