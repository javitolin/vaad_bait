SHELL := /bin/bash

# Personal settings live in config.env, which is gitignored.
ifneq (,$(wildcard config.env))
include config.env
export
endif

VENV := .venv/bin

.PHONY: help venv layers test dev keys init plan apply outputs cert-status add-user superadmin disable-user reset-password backup

help:
	@grep -E '^[a-z-]+:.*?## ' $(MAKEFILE_LIST) | sed 's/:.*## /\t/'

venv: ## create the local python env
	python3 -m venv .venv && $(VENV)/pip install -q --upgrade pip && $(VENV)/pip install -q -r requirements.txt uvicorn boto3

layers: ## build the lambda dependency layer (no container runtime needed)
	./layers/build.sh

test: ## run the unit tests
	$(VENV)/python -m unittest discover -s tests -t .

dev: ## localhost:8000 on .devdata/, login skipped; as someone else: make dev AS=email PORT=8001
	DEV_USER=$(or $(AS),dev@example.com) DEV_KIND=$(if $(AS),member,superadmin) DATA_DIR=.devdata \
	  $(VENV)/uvicorn main:app --app-dir app --reload --port $(or $(PORT),8000)

keys: ## write the session HMAC key and the master key to SSM (once)
	./scripts/bootstrap-keys.sh

init: ## terraform init against the S3 backend
	cd terraform && terraform init -backend-config=backend.hcl

plan: ## show pending infrastructure changes
	cd terraform && terraform plan

apply: ## apply infrastructure and app code
	cd terraform && terraform apply

outputs:
	cd terraform && terraform output

cert-status: ## acm validation state
	@aws acm list-certificates --query "CertificateSummaryList[?DomainName=='$(VAAD_DOMAIN)'].CertificateArn" --output text \
	  | xargs -I{} aws acm describe-certificate --certificate-arn {} --query 'Certificate.Status' --output text

add-user: ## a login for yourself (everyone else: the admin and users pages): make add-user EMAIL=you@example.com
	@test -n "$(EMAIL)" || { echo "usage: make add-user EMAIL=you@example.com"; exit 1; }
	@pool=$$(cd terraform && terraform output -raw user_pool_id); \
	 pw="Vaad-$$($(VENV)/python -c 'import secrets,string;a=string.ascii_letters+string.digits;print(str(secrets.randbelow(10))+"".join(secrets.choice(a) for _ in range(14)))')"; \
	 aws cognito-idp admin-create-user --user-pool-id $$pool --username "$(EMAIL)" \
	   --user-attributes Name=email,Value="$(EMAIL)" Name=email_verified,Value=true \
	   --message-action SUPPRESS --query 'User.UserStatus' --output text >/dev/null && \
	 aws cognito-idp admin-set-user-password --user-pool-id $$pool --username "$(EMAIL)" --password "$$pw" && \
	 echo "" && echo "  user:     $(EMAIL)" && echo "  password: $$pw" && \
	 echo "  change it at first sign-in, then register a passkey."

superadmin: ## make a login the service owner (the /admin page); next sign-in: make superadmin EMAIL=...
	@test -n "$(EMAIL)" || { echo "usage: make superadmin EMAIL=you@example.com"; exit 1; }
	@pool=$$(cd terraform && terraform output -raw user_pool_id); \
	 aws cognito-idp admin-add-user-to-group --user-pool-id $$pool --username "$(EMAIL)" --group-name superadmin && \
	 echo "  $(EMAIL): superadmin"

disable-user: ## block a user's sign-in: make disable-user EMAIL=...
	@test -n "$(EMAIL)" || { echo "usage: make disable-user EMAIL=you@example.com"; exit 1; }
	@pool=$$(cd terraform && terraform output -raw user_pool_id); \
	 aws cognito-idp admin-disable-user --user-pool-id $$pool --username "$(EMAIL)" && echo "  $(EMAIL): disabled"

reset-password: ## reset a password: make reset-password EMAIL=you@example.com
	@test -n "$(EMAIL)" || { echo "usage: make reset-password EMAIL=you@example.com"; exit 1; }
	@pool=$$(cd terraform && terraform output -raw user_pool_id); \
	 pw="Vaad-$$($(VENV)/python -c 'import secrets,string;a=string.ascii_letters+string.digits;print(str(secrets.randbelow(10))+"".join(secrets.choice(a) for _ in range(14)))')"; \
	 aws cognito-idp admin-set-user-password --user-pool-id $$pool --username "$(EMAIL)" --password "$$pw" && \
	 echo "" && echo "  user:     $(EMAIL)" && echo "  password: $$pw" && \
	 echo "  must be changed at next sign-in. Any passkey already registered still works."

backup: ## download the control database and every building's database, decrypted, to backups/
	@BUCKET=$$(cd terraform && terraform output -raw bucket) $(VENV)/python -I scripts/backup.py
