# Multi-tenant plan

Goal: let other buildings use the app, each with its own treasurer, guests and
books, on the same deployment. **Phase 1 is live** (since 2026-11-28); phase 3
is live for the pages only (since 2026-11-28); phases 2 and 4 are not started.

## Shipping phase 1 (one time, done 2026-11-28)

Kept as the record of how live was moved. In this order, so there was no
moment when nobody could sign in:

1. `make test`, `git push`.
2. `make keys`: creates the master key in SSM.
3. Copy the old database aside: `aws s3 cp s3://<bucket>/db/vaad.sqlite backups/`.
4. `BUCKET=<bucket> .venv/bin/python -I scripts/move_to_buildings.py --name "<building>" --email <you>`,
   at a quiet moment (a save between this and step 6 lands only in the old file).
5. AWS console → AWS Backup → Settings → Service opt-in: S3 must be on.
6. `make apply`. **This creates the backup vault lock: after three days it can
   never be removed, and each nightly backup stays (and is billed) for a year.**
7. `make superadmin EMAIL=<you>`, sign in again (old cookies stop working).
8. **Save the master key offline** (see README) and check the next morning that
   the first backup job succeeded (AWS Backup → Jobs).

## Model: one SQLite file per building, one shared app

Each building keeps its own database file and files in S3, exactly like today,
under its own prefix. The app, Lambda, CloudFront and Cognito pool are shared.

- `ledger.py` does not change: no `tenant_id` column in every query, so a
  forgotten `WHERE` cannot leak one building's books to another.
- Receipt numbering, settings, backups, export and delete stay per building
  with no extra work.
- Save conflicts can only happen inside one building (a few users), so the
  `If-Match` store keeps working as is.

Rejected:

- **Shared database with `tenant_id`** (Postgres, DSQL): rewrites every query,
  and a "real" database was already turned down.
- **A full stack per building** (own bucket, pool, Lambda, cert): no code
  changes, but every deploy becomes N `terraform apply` runs and N Cognito
  pools. Fine for 2-3 friendly buildings, not beyond.

## What changes

| Area | Today | Multi-tenant |
|---|---|---|
| S3 layout | `db/vaad.sqlite`, `receipts/...` | `t/<tid>/db/vaad.sqlite`, `t/<tid>/receipts/...`. `Store` adds the prefix; keys saved in the DB stay relative, so they need no change. |
| DB lifecycle rule | prefix `db/` | Lifecycle prefixes take no wildcards: tag database objects `kind=db` on upload and filter on the tag. |
| Store | one global `store` | `store_for(tid)`: a small dict of `Store`s, each with its own /tmp file and ETag. |
| Who belongs where | nothing | `control/control.sqlite`, same `Store` pattern, rarely written: `tenants(id, slug, name, status, created_at)`, `members(email, tid, role)`, `invites`. |
| Session | `email\|role\|expires` | `email\|tid\|expires`; role read from `members` on every request, so revoking or demoting is immediate (today it waits for the session to expire). |
| Roles | treasurer = Cognito group; viewer and resident (with apartment) = `users` table in the building's database, checked per request | `members(email, tid, role, apt_id)` in the control database, treasurer included; the Cognito group goes away. |
| Apartments | `APARTMENTS = 12` in `db.py` | set when the building is created. |
| Users | the treasurer's users page creates the Cognito login and shows a one-time password to send by WhatsApp or email | same page, writing `members` rows; a new building's first treasurer comes from signup. No SES needed while invites go out from the treasurer's own phone. |
| Domain | one host | stay on one host and pick the building from the session. A subdomain per building needs a wildcard cert and wildcard DNS, and Cognito callback URLs cannot be wildcards. |
| Migrations | run when a database is opened | same, plus `scripts/migrate_all.py` to run them across every building under watch. |
| Languages | Hebrew only, strings inline in templates, Python and PDFs | Hebrew, English, Russian. **Pages done:** `_()` with the Hebrew text as the key and one JSON catalogue per language (`app/locales/`; JSON instead of `gettext` .po/.mo, which needs a compile step), `dir` follows the language, chosen per browser in the footer. **Not done:** receipts, statements, WhatsApp texts and invites are still Hebrew only; they would follow a per-building setting, since residents receive them. Rubik covers Latin and Cyrillic, so the PDFs can keep one font. |

## Isolation rules (required)

- The building comes only from the session plus a `members` check, never from a
  URL, form field or header.
- Every S3 read and write goes through `Store`, which adds the prefix. No route
  builds an S3 key itself.
- Tests: a member of building A asking for one of A's receipt numbers, expense
  files or statements while inside building B gets 404; a user with no
  membership gets nothing.
- **Per-building encryption.** Each building gets a random 256-bit data key,
  stored in `tenants` wrapped (encrypted) by one master key kept in SSM. The
  database file and every PDF are encrypted with AES-GCM (`cryptography`,
  already a dependency) before upload. The key is picked from the session's
  building, so a bug that loads another building's file fails to decrypt
  instead of leaking it. Deleting a building deletes its key, which makes every
  old S3 version unreadable too (versioning otherwise keeps them).
  The building ID alone must not be the key or its seed: it is not secret (it
  is in sessions, logs and S3 paths), so anyone who knows it could derive the key.
- Optional extra layer: per-building AWS credentials from STS with a session
  policy limited to `t/<tid>/*`, cached per building.

## Super-admin dashboard

For the service owner, not for treasurers: how many buildings, users and
requests, and which buildings are active. It shows counts only, never names,
phones, amounts or anything else from a building's data.

- Access: a separate Cognito group `superadmin`, a `/admin` route open to that
  role only, and no building selected in the session, so it cannot open a
  building's pages either.
- Source: the control database holds buildings and memberships; sizes, file
  counts and the last save come from the bucket listing, so no building's data
  is opened. (Updating a row in the control database on every save, as first
  planned, would make every building's saves compete for one file.)
- Requests and errors: one structured log line per request with the building
  ID (no email), counted with CloudWatch Logs Insights.
- Shows: buildings (active in the last 30 days, total), users by role,
  requests and errors per day, storage, Cognito monthly active users against
  the free tier.

## Phases

1. **Building-aware core, invite-only.** `store_for(tid)`, control database,
   memberships, a building switcher for anyone in more than one, per-building
   encryption (from the start: adding it later means re-encrypting every
   file). Move this building to `t/<tid>/` with a server-side copy, keeping
   the old keys as a backup. New buildings are created by a script. A first
   super-admin page: the building list with counts.
2. **Self-serve.** Signup, a setup wizard (name, address, number of apartments,
   fee, start month), treasurers invite their own guests.
3. **Languages.** Pages in English and Russian: done. Left: a per-building language
   for receipts, PDFs and the texts sent to residents.
4. **Running it as a service.** Terms and a privacy policy (the service would
   hold residents' names, phones and debts for other buildings, so Israeli
   privacy law applies), export and delete for a building, the full
   super-admin dashboard, per-building error alerts, billing (by hand at first).

## Risks

- One building seeing another's data is the bug that ends the service. The
  isolation rules and their tests are the main defence.
- Migrations across many databases: a failed one leaves buildings on different
  versions until the runner is fixed and rerun.
- Support: treasurers who are not technical, in Hebrew, English and Russian.
- Cost stays near zero per building; see the pricing demo below.

## Pricing (demo)

Illustrative numbers, us-east-1, prices as of late 2026. Check them again
before charging anyone.

**What a building costs to run.** A 12-apartment building with a treasurer,
two viewers and ten residents: about 8 monthly active users and 500 requests
a month (mostly the treasurer).

| Item | Usage per month | Cost |
|---|---|---|
| Lambda (arm64, 512 MB, ~0.4 s) | 500 requests, ~100 GB-s | ~$0.0014 |
| S3 requests | ~1,000 GET, ~150 PUT | ~$0.0012 |
| S3 storage | ~40 MB (database versions, PDFs) | ~$0.001 |
| CloudFront | a few MB | free (always-free tier) |
| CloudWatch Logs | ~0.5 MB | ~$0.0003 |
| Cognito Essentials | 8 monthly active users | free up to 10,000 per account, then $0.015 each |
| **Total** | | **~$0.005; ~$0.13 once past Cognito's free tier** |

Cognito is the only cost that matters, and it only starts after roughly 1,250
such buildings. The Lambda always-free tier (1M requests, 400,000 GB-s) covers
about 4,000 of them. Fixed costs: the domain, and one KMS key ($1/month) if
the master key moves from SSM to KMS.

**What to charge (example).** Per apartment, so small and large buildings pay
in proportion, plus VAT (18%):

| Building | Apartments | Active users | AWS cost/month | Price at ₪2/apartment/month |
|---|---|---|---|---|
| Small | 8 | 5 | ~$0.004 (~$0.08 past free tier) | ₪16 |
| Typical | 12 | 8 | ~$0.005 (~$0.13) | ₪24 |
| Tower | 60 | 35 | ~$0.02 (~$0.55) | ₪120 |

At 100 typical buildings that is ₪2,400/month in revenue against a few dollars
of AWS. The real costs are elsewhere: the payment processor's monthly and
per-charge fees (so bill yearly), an accountant, registering a business to
issue invoices, and support time. A free tier, say one building up to 8
apartments with no resident logins, keeps word-of-mouth signups easy.
