# Multi-tenant plan (not built)

Goal: let other buildings use the app, each with its own treasurer, guests and
books, on the same deployment. This is a plan only; nothing here exists yet.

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
| Roles | Cognito group `treasurer` | `members.role`; the Cognito group goes away. |
| Apartments | `APARTMENTS = 12` in `db.py` | set when the building is created. |
| Users | `make add-user` | treasurer invites from Settings; the Lambda gets `cognito-idp:AdminCreateUser`. Email through SES: Cognito's built-in sender is capped at 50 emails a day. |
| Domain | one host | stay on one host and pick the building from the session. A subdomain per building needs a wildcard cert and wildcard DNS, and Cognito callback URLs cannot be wildcards. |
| Migrations | run when a database is opened | same, plus `scripts/migrate_all.py` to run them across every building under watch. |

## Isolation rules (required)

- The building comes only from the session plus a `members` check, never from a
  URL, form field or header.
- Every S3 read and write goes through `Store`, which adds the prefix. No route
  builds an S3 key itself.
- Tests: a member of building A asking for one of A's receipt numbers, expense
  files or statements while inside building B gets 404; a user with no
  membership gets nothing.
- Optional extra layer: per-building AWS credentials from STS with a session
  policy limited to `t/<tid>/*`, cached per building.

## Phases

1. **Building-aware core, invite-only.** `store_for(tid)`, control database,
   memberships, a building switcher for anyone in more than one. Move this
   building to `t/<tid>/` with a server-side copy, keeping the old keys as a
   backup. New buildings are created by a script.
2. **Self-serve.** Signup, a setup wizard (name, address, number of apartments,
   fee, start month), treasurers invite their own guests, SES.
3. **Running it as a service.** Terms and a privacy policy (the service would
   hold residents' names, phones and debts for other buildings, so Israeli
   privacy law applies), export and delete for a building, an admin page,
   per-building error alerts, billing (by hand at first).

## Risks

- One building seeing another's data is the bug that ends the service. The
  isolation rules and their tests are the main defence.
- Migrations across many databases: a failed one leaves buildings on different
  versions until the runner is fixed and rerun.
- Support: treasurers who are not technical, in Hebrew.
- Cost stays near zero per building (S3 requests, Lambda time, Cognito monthly
  active users); check current Cognito pricing before opening signup.
