# Working on vaad_bait

A ועד בית (building committee) app: monthly dues per apartment, cheques and
transfers, numbered PDF receipts sent on WhatsApp, expenses, the bank and
treasurer accounts, and yearly reports. Hebrew (RTL) first, the interface also in
English and Russian, mobile-first. Several
buildings on one deployment, each with its own encrypted data, treasurers,
viewers and residents. Live at https://vaad.asadodevculture.com, about $1/month.

`PLAN.md` is the original design and `MULTI_TENANT.md` the plan for serving
other buildings (phase 1 built); this file is the current state. `README.md`
has first-time setup.

## How to work here (the user's rules)

- **Local first, ship at the end.** Iterate on `make dev` (localhost:8000,
  `.devdata/`, login skipped) and commit locally. Only when the user says
  "ship it": run tests, `git push`, `make apply`, check Lambda logs. Don't
  deploy or push after every change.
- **Never touch `~/projects/aws_gallery`** or any of its AWS resources (code,
  git, buckets, state bucket). Reading it for patterns is fine.
- AWS profile is `personal` (`config.env`, gitignored). The other local
  profiles are work accounts; never use them here.
- Repo: `git@github-personal:javitolin/vaad_bait.git`, branch `main`, commit
  as the user's personal identity (set in this repo's git config). No
  force-push without asking.
- Present plans for review in Crit when the user asks for a plan review.
- Personal data (residents' names, phones) lives only in the database, never in
  the repo, tests or commit messages. Use made-up names in tests.
- **Other income / offsets** (`incomes` table): keep all wording generic. The
  user decides the descriptions; never add example descriptions or name a
  specific use of it anywhere (code, UI, tests, commits, docs).

## Layout

```
app/            the whole web app (deployed as the Lambda zip)
  main.py       FastAPI routes; Mangum handler for Lambda
  ledger.py     all money logic (pure functions over a sqlite3 connection)
  db.py         a building's schema, migrations, settings
  control.py    the service-wide database: buildings, members, wrapped building keys
  store.py      SQLite-file-in-S3 store, encrypted per building (or a local dir without BUCKET)
  auth.py       Cognito PKCE + HMAC session cookie (ported from aws_gallery)
  i18n.py       interface languages: _() and the language cookie; translations in locales/{en,ru}.json
  pdf.py        receipts, apartment statements, yearly summary (fpdf2, Hebrew)
  templates/    Jinja; _ui.html holds macros (icon, status chip, cell data)
  static/       app.css, app.js, fonts/ (Rubik: TTF for PDFs, WOFF2 for UI)
terraform/      modules: storage, auth (Cognito), app (Lambda), cdn (CloudFront+ACM), backup (AWS Backup)
layers/build.sh Lambda layer from requirements.txt, no Docker (manylinux arm64 wheels)
scripts/        bootstrap-keys.sh (SSM session + master keys), backup.py, move_to_buildings.py
                (one-time move to the building layout), import_xlsx.py (one-time import, pre-buildings)
tests/          stdlib unittest: `make test`
```

## Architecture

```
vaad.asadodevculture.com -> CloudFront (ACM cert) -> Lambda function URL (OAC, AWS_IAM)
  /auth/*  Cognito managed login (passkeys + password), PKCE, HMAC cookie `vaad_user`
           = email|kind|expires; kind = superadmin if in Cognito group `superadmin`, else member
  else     session checked in middleware, which reads the user's memberships from the control
           database on every request (none = no access), picks the building (cookie
           `vaad_building`, only among their own), and sets the building's store for the request.
           Routes are gated by ACCESS (below). DEV_USER (dev@example.com, superadmin) only
           locally, refused on Lambda.
S3 bucket (private, versioned, SSE-S3, Block Public Access on; name in terraform.tfvars)
  control/db/control.sqlite       buildings, members, wrapped keys (master key)
  t/<id>/db/vaad.sqlite           a building's database
  t/<id>/receipts/<year>/<no>.pdf rendered on first open or print, then kept; voiding writes <no>-void.pdf
  t/<id>/expenses/<year>/<id>-<n>.<ext>  vendor receipts (photo/PDF)
  t/<id>/documents/<random>.<ext>        documents (photo/PDF), a random name so a deleted one's key never returns
  t/<id>/summaries/<year>.pdf     yearly summary, overwritten each time (versions keep history)
  db/, receipts/, ...             the single-building layout from before the move, kept as a backup
```

- **Store**: `main.store` is the current request's building (a ContextVar set
  by the middleware from the user's own memberships; no route picks a
  building). Each request downloads that building's database (cached in
  /tmp by ETag), and a write uploads it with `If-Match`; a race raises
  `Conflict` ("try again" page) instead of overwriting. Use `store.read()` /
  `store.write()`; never write in a read block. Keys saved in a building's
  database (`s3_key`) are relative; Store adds `t/<id>/`.
- **Encryption**: in S3 every object is AES-GCM with its building's random data
  key; the object's full key is bound in, so a file copied to another path or
  building does not decrypt. Building keys sit in `tenants.wrapped_key`,
  wrapped by the master key (SSM `/vaad/master-key`, bound to the building
  id). The control database is encrypted with the master key itself. Losing
  the master key loses everything: it is only in SSM. Local `.devdata` is not
  encrypted.
- **Lifecycle**: S3 keeps the 90 newest previous versions of databases only
  (matched by the `kind=db` tag every save carries, plus the old `db/` prefix).
- **Daily backups**: AWS Backup copies the whole bucket at 01:00 UTC into the
  `vaad` vault and keeps each copy 365 days. The vault has a compliance-mode
  Vault Lock: three days after it is first applied, nobody (root included) can
  delete a backup early or remove the lock. Backups hold the encrypted objects,
  so restoring needs the master key too.
- **Form posts go through `fetch`** with an `x-amz-content-sha256` header (app.js
  `bodyHash`), because CloudFront OAC signs requests to the function URL and
  Lambda rejects unsigned bodies. Multipart uploads hash the exact bytes; photos
  are shrunk in the browser (Lambda payload limit is 6 MB). The body is built
  with `new FormData(form, event.submitter)` before buttons are disabled, so a
  clicked button's `name=value` (the grid's payment method) is sent.
- **Roles** (RBAC in main.py), per building, from `members`: treasurer =
  everything in that building. `ACCESS` maps each route's function name to the
  other roles allowed; a route missing from it is the treasurer's only, so new
  routes start closed. `ADMIN` routes (`/admin`) are for superadmins only,
  whatever their building role; a superadmin sees a building's pages only
  through a membership there. *viewer*: read-only pages,
  no Settings, no WhatsApp sending. *resident*: `/me` (own months, receipts,
  contact details), own receipt and statement PDFs, building expenses, and the
  yearly summary without the per-apartment table (not stored). Routes a
  resident can open call `own()`, which answers for another apartment exactly
  like for one that does not exist. Templates use `editor` and `role` (set by
  `render()`); read-only data forms use `<fieldset disabled>`.
- **Users page** (`/users`, treasurer): adds treasurers, viewers and residents
  to the building. A new email gets a Cognito login and a one-time password
  shown once, sent by WhatsApp or email; an email that already has a login is
  never changed by being added, except one made in the last 10 minutes and
  never signed into, by no other building, not a superadmin (an add that was
  retried or sent again), which gets a fresh one-time password. "New password" refuses a login that belongs to
  another building too (else one building's treasurer could take over its
  access elsewhere), and removing someone disables the login only if no other
  building has them. The Lambda may create/enable/disable/reset logins but not
  add to the superadmin group, and refuses to touch a superadmin's login.
- **Admin page** (`/admin`, superadmin): buildings with member counts and
  storage from the bucket listing (no building's data is opened), and a form
  to create a building with its first treasurer.
- **Languages**: pages are Hebrew, English or Russian, picked per browser in the
  page footer (cookie `vaad_lang`, Hebrew by default; not guessed from the browser,
  since many Hebrew speakers run English phones). The Hebrew text is the key: wrap
  every text a page shows in `_()` (templates and Python alike, `{name}` placeholders,
  `_("דירה {n}", n=3)`) and add it to both `locales/*.json`. `tests/test_i18n.py`
  fails on Hebrew left outside `_()` in templates, on missing or unused entries and on
  mismatched placeholders. Receipts, PDFs, WhatsApp texts and the new-user invite
  stay Hebrew: residents receive them. So `ledger.period_he` and `METHOD_HE` stay
  Hebrew for PDFs, and pages use the `period`/`periods` filters and `_(METHOD_HE[m])`.
  `dir` follows the language: use logical CSS (`inline-start`), not left/right.
- A redirect back to the same URL triggers `location.reload()` so the scroll
  position is kept.
- `refresh()` in main.py creates missing dues charges and due recurring
  expenses; it is called by the pages that show balances.
- Static asset URLs carry a content hash (`asset_version`) so deploys never
  serve stale JS/CSS.

## Data model and rules

Money is integer agorot everywhere. Periods are `YYYY-MM`.

Per building (`db.py`; `control.py` holds `tenants` and `members(email, tid,
role, apt_id)`, role `treasurer|viewer|resident`, `apt_id` for residents only):

- `apartments` (ids 1..N, N set when the building is created), `charges` (dues per month; `opening` debt; `other`)
- `payments`: method `transfer|cheque|cash|bit|offset`; `account` follows the
  method (transfer/cheque -> bank, else -> treasurer, enforced by CHECK);
  status `held` (marked as received, no receipt yet) | `cleared` | `bounced` | `void`.
  `months` (default 1): one payment covers `period` and the months after it
  (e.g. a cheque every two months, picked in the grid popup); the grid,
  statement and yearly summary spread it with `ledger.covers()`.
- `receipts`: numbers start at 1000, never reused; triggers allow only voiding,
  once, and forbid deletes. Receipts are **issued to the apartment**
  ("התקבל מאת: דירה N"), not to a person.
- `expenses` (+ `expense_files`), `recurring` (monthly rules; each month's
  expense is created when its day arrives, never ahead), `incomes`,
  `transfers` (bank <-> treasurer), `bank_statements` (typed in from paper),
  `items` (the inventory: name, count, where kept) and `loans` (some of an item handed to a free-text
  holder; `returned_on` empty while out; on hand = qty - open loans; `/inventory`, viewers read,
  treasurers change; new tables, so no migration),
  `documents` (title, free-text category suggested from the existing ones, optional `apt_id`, one photo/PDF
  each, max 5 MB; `/documents`, treasurer only since it is not in `ACCESS`; with a category chosen, a strip shows
  which apartments have a document in it; deleting drops the row, the file stays in S3 like an expense's; new
  table, so no migration),
  `settings` (key/value, defaults in `db.DEFAULT_SETTINGS`).
- Apartment balance = charges - cleared payments (positive = owes).
- Account balances count from `accounts_start` with `opening_bank` /
  `opening_treasurer`. The treasurer account (קופת גזבר) negative = the ועד
  owes the treasurer; offset dues and treasurer-kept income reduce it.
- Bulk deposit takes numbered held cheques for the current month or earlier.
  There is no cheque due date (removed on purpose).

### Migrations

`db.SCHEMA` is the version-1 baseline and must not change for existing tables.
A new database runs `SCHEMA` then `MIGRATIONS[1:]`; an existing one runs the
migrations after its `PRAGMA user_version`. **New tables** can be added to
`SCHEMA` (`CREATE TABLE IF NOT EXISTS`). **Changes to existing tables** go in a
new `MIGRATIONS` entry (ADD/DROP COLUMN, or a rebuild for CHECK changes). Live
and local are at version 6. Each building migrates when its database is next
opened; when shipping a migration, run it on every live building under watch
(for each: `Store.write()` with no changes -> verify `user_version`).

## Live data vs local data

They are separate: live in S3 (encrypted), local in `.devdata/` (`control/` and
`t/<id>/vaad.sqlite`; local was moved to this layout on 2026-11-28, the old
`.devdata/vaad.sqlite` and a copy in `backups/` stay as backups). Live was moved on
2026-11-28 (building `b717a1adbfb4`); the old `db/`, `receipts/`... objects stay in
the bucket as a backup, unencrypted by the app.
The user edits both. Before copying data in either direction, diff them row by
row (compare by content, not ids) and merge; never blindly overwrite. Back up
local to `backups/` (gitignored) first. One-off data scripts run with
`.venv/bin/python -I`, use `Store` with `BUCKET` and a **temp dir** (never
`.devdata`, or the live copy would replace the local one), and stay out of the
repo.

## Gotchas

- DNS for asadodevculture.com is at **Sered** (domain registered in Route 53
  Domains, no hosted zone); the user adds records there. Its SOA negative TTL
  is 24h: never look up a new hostname before its record exists. If cached as
  NXDOMAIN, purge 1.1.1.1 (`POST https://one.one.one.one/api/v1/purge?domain=<host>&type=A`)
  and have the user flush macOS DNS.
- Terraform state is in its own bucket (see `terraform/backend.hcl`, gitignored).
- `sqlite3.Row` never equals a tuple: build sets with `tuple(row)`.
- Hebrew PDFs need fpdf2 text shaping (`uharfbuzz`) for correct bidi; use
  words, not minus signs, for balances in PDFs. fpdf2 tables are laid out LTR,
  so `pdf._table` reverses the columns.
- Headless Chrome screenshots below ~500px wide are cut off; that is the
  browser's minimum window, not the layout.
- In zsh, don't name a loop variable `path` (it is tied to `PATH`).

## Commands

```
make dev        # localhost:8000, .devdata/, no login, dev@example.com as superadmin + treasurer
make dev AS=x@example.com PORT=8001   # a second server, as that member (their memberships decide)
make test       # unittest suite
make layers     # rebuild layers/deps.zip after changing requirements.txt
make apply      # deploy infra + app code (terraform apply)
make backup     # every live database, decrypted, into backups/<time>/
make keys       # session HMAC key and master key in SSM, if missing
make add-user EMAIL=...    # a login for yourself; everyone else: the admin and users pages
make superadmin EMAIL=...  # the /admin page; applies at next sign-in
make disable-user EMAIL=...
```

## Status and open ideas

Done: marking months, לטיפול processing (cheque numbers inline, deposit,
send receipts), receipts (plus a cut-out print sheet, 6 per A4), statements, expenses with vendor files, recurring
expenses, other income/offsets, transfers, bank reconciliation, yearly
summary, debt reminders, settings, Excel import.

Roles (treasurer, viewer, resident), the users page, multi-tenant phase 1
(buildings, encryption, switcher, admin page) and nightly locked backups: live
since 2026-11-28.
The interface in English and Russian (phase 3, pages only): live since 2026-11-28. Phases 2 and 4 in `MULTI_TENANT.md` (signup, billing...): not started.

Not done, only if asked: bank CSV import (needs online bank access). Rejected: cheque photos, a monthly report, a "real" database (the user
chose SQLite in S3 over Aurora DSQL/RDS).
