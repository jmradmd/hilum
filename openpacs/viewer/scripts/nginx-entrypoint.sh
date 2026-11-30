#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
set -eu

: "${ORTHANC_ADMIN_PASSWORD:?Set ORTHANC_ADMIN_PASSWORD via environment}"

export ORTHANC_AUTH_HEADER="$(printf '%s' "${ORTHANC_USERNAME:-admin}:${ORTHANC_ADMIN_PASSWORD}" | base64 | tr -d '\n')"
export ORTHANC_UPSTREAM="${ORTHANC_UPSTREAM:-http://orthanc:8042}"

: "${RELAY_UPSTREAM:?}" "${RAD_AGENT_UPSTREAM:?}" "${ASR_UPSTREAM:?}" "${BRIDGE_UPSTREAM:?}"
envsubst '${ORTHANC_AUTH_HEADER} ${ORTHANC_UPSTREAM} ${RELAY_UPSTREAM} ${RAD_AGENT_UPSTREAM} ${ASR_UPSTREAM} ${BRIDGE_UPSTREAM}' \
  < /etc/nginx/templates/openpacs.conf.template \
  > /etc/nginx/conf.d/default.conf

unset ORTHANC_ADMIN_PASSWORD ORTHANC_AUTH_HEADER

exec nginx -g 'daemon off;'
