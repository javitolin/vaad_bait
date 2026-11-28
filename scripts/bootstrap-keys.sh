#!/usr/bin/env bash
# Writes the session-cookie HMAC key and the master key straight to SSM, so they
# never touch Terraform state or the repo. Created only if absent; safe to re-run.
set -euo pipefail

HMAC_PARAM="${HMAC_PARAM:-/vaad/session/hmac-key}"

if aws ssm get-parameter --name "$HMAC_PARAM" >/dev/null 2>&1; then
  echo "session key -> exists, left alone (rotating it signs you out)"
else
  aws ssm put-parameter \
    --name "$HMAC_PARAM" \
    --type SecureString \
    --description "HMAC key for the vaad session cookie" \
    --value "$(openssl rand -hex 32)" >/dev/null
  echo "session key -> SSM $HMAC_PARAM"
fi

MASTER_PARAM="${MASTER_PARAM:-/vaad/master-key}"

if aws ssm get-parameter --name "$MASTER_PARAM" >/dev/null 2>&1; then
  echo "master key -> exists, left alone (losing it loses every building's data)"
else
  aws ssm put-parameter \
    --name "$MASTER_PARAM" \
    --type SecureString \
    --description "Wraps each building's data key (vaad)" \
    --value "$(openssl rand -base64 32)" >/dev/null
  echo "master key -> SSM $MASTER_PARAM"
fi
