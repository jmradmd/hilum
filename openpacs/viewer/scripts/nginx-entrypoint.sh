#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
set -eu

: "${ORTHANC_ADMIN_PASSWORD:?Set ORTHANC_ADMIN_PASSWORD via environment}"

export ORTHANC_AUTH_HEADER="$(printf '%s' "${ORTHANC_USERNAME:-admin}:${ORTHANC_ADMIN_PASSWORD}" | base64 | tr -d '\n')"
export ORTHANC_UPSTREAM="${ORTHANC_UPSTREAM:-http://orthanc:8042}"
export PUBLIC_PATIENT_BASE_URL_ESC="$(printf '%s' "${PUBLIC_PATIENT_BASE_URL:-}" | tr -d '\r\n' | sed 's/\\/\\\\/g; s/"/\\"/g')"

: "${RELAY_UPSTREAM:?}" "${RAD_AGENT_UPSTREAM:?}" "${ASR_UPSTREAM:?}" "${BRIDGE_UPSTREAM:?}"
envsubst '${ORTHANC_AUTH_HEADER} ${ORTHANC_UPSTREAM} ${RELAY_UPSTREAM} ${RAD_AGENT_UPSTREAM} ${ASR_UPSTREAM} ${BRIDGE_UPSTREAM} ${PUBLIC_PATIENT_BASE_URL_ESC}' \
  < /etc/nginx/templates/openpacs.conf.template \
  > /etc/nginx/conf.d/default.conf

unset ORTHANC_ADMIN_PASSWORD ORTHANC_AUTH_HEADER

exec nginx -g 'daemon off;'
