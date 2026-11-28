# ועד בית

Payments, cheques and receipts for a 12-apartment building committee, for one treasurer.
Receipts are numbered PDFs sent to residents on WhatsApp. Runs on AWS for under a dollar a month.

See `PLAN.md` for the design and what comes next.

## How it works

```
vaad.asadodevculture.com
   └── CloudFront (ACM cert)
        └── vaad-app Lambda (function URL, OAC + AWS_IAM)
             ├── /auth/*  Cognito managed login, PKCE, passkeys
             └── the app  FastAPI + Jinja, session cookie checked on every request
S3 bucket (private, versioned)
   db/vaad.sqlite            the whole database, written back with If-Match
   receipts/<year>/<no>.pdf  rendered on first open, then kept
```

Each Lambda instance caches the SQLite file in `/tmp` by ETag. A save that races
another fails with a "try again" page instead of overwriting it, and every save is
an S3 version, so any bad write can be rolled back.

## First-time setup

DNS for `asadodevculture.com` lives at the registrar, so two records are added by hand.

    cp config.env.example config.env                    # profile + domain
    cp terraform/backend.hcl.example terraform/backend.hcl
    cp terraform/terraform.tfvars.example terraform/terraform.tfvars
    make venv && make layers
    make keys                                           # session + master keys -> SSM
    make init
    cd terraform && terraform apply -target=module.cdn.aws_acm_certificate.vaad

Add the printed `acm_validation_record` CNAME at the registrar and wait for
`make cert-status` to say `ISSUED`, then:

    make apply

Point a `vaad` CNAME at the `distribution_domain` output, create your user, make
it the service owner, and sign in:

    make add-user EMAIL=you@example.com
    make superadmin EMAIL=you@example.com

On the **admin page** (ניהול), create a building with its treasurer (yourself, or
someone else, who gets a one-time password). In the building, fill in the
apartments and **Settings** (treasurer, the month dues start, the WhatsApp message).

Everyone else is added on the building's **users page** (Settings → משתמשים):
treasurers, read-only logins (committee, auditor) and residents bound to their
apartment. The page creates the login and shows a one-time password to send by
WhatsApp or email.

**The master key** (SSM `/vaad/master-key`) unlocks every building's data,
backups included. Keep a copy offline (a password manager), and never delete
or overwrite the parameter:

    aws ssm get-parameter --name /vaad/master-key --with-decryption --query Parameter.Value --output text

## Backups and restoring

- **Every save** is an S3 version; each database keeps its last 90.
- **Every night** AWS Backup copies the whole bucket into the `vaad` vault and
  keeps each night's copy for a year. The vault is locked: nobody can delete a
  copy before its year is up, the AWS root user included.
- **`make backup`** downloads every database, decrypted, to `backups/`.

To restore: AWS console → AWS Backup → Backup vaults → `vaad` → pick the night →
Restore, into a new bucket. Then copy the objects you need back to **the same
key** in the app's bucket (`aws s3 cp s3://<restored>/<key> s3://<bucket>/<key>`):
each object's encryption is bound to its key, so it only opens there.

## Day to day

    make dev      # localhost:8000 against .devdata/, login skipped
    make test
    make apply    # ships infrastructure and app code changes
    make backup   # every live database, decrypted, into backups/<time>/

## Rules that keep the books trustworthy

- **Receipt numbers start at 1000 and are never reused.** SQLite triggers block
  deleting a receipt or changing one other than voiding it, once.
- **Voiding** writes a new `-void.pdf` key; the PDF the resident already has stays as it was.
- **No `s3:DeleteObject`** in the Lambda role.
- `DEV_USER` turns login off for `make dev`; the app refuses to start on Lambda if it is set.
  Locally dev@example.com is a superadmin; its memberships in `.devdata/control/` decide the rest.
- **Every route is closed to everyone but the building's treasurer** unless `ACCESS` in
  `main.py` opens it to a role; a resident's routes also check the apartment is theirs.
- **Buildings never see each other.** The building comes only from the user's own
  memberships, and each building's files are encrypted with its own key, bound to their path.
- Form posts go through `fetch` with an `x-amz-content-sha256` header, because CloudFront
  signs requests to the function URL and Lambda rejects unsigned bodies.
