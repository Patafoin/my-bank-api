# My Bank API

🇫🇷 [Lire en français](https://github.com/Patafoin/my-bank-api/blob/main/README.fr.md)

Self-hosted, headless personal finance backend, modelled on desktop money managers such as MS Comptes Bancaires. Its main client is the Home Assistant integration [My Bank](https://github.com/Patafoin/ha-my-bank).

Python 3.13 · FastAPI · SQLAlchemy 2 + Alembic · SQLite (WAL). About 60–100 MB of RAM.

## Installation

### Home Assistant app (add-on)

Requires Home Assistant OS or a Supervised installation (amd64 or aarch64); tested on Home Assistant OS 18.3 with Home Assistant 2026.10.0. Settings → **Apps** → **Install app** → ⋮ → **Repositories**, add `https://github.com/Patafoin/ha-addons`, then install **My Bank API** (older Home Assistant versions call apps *add-ons*). The app creates a token for Home Assistant and announces itself: the My Bank integration is set up with one click. See the app documentation.

### Docker

```bash
curl -O https://raw.githubusercontent.com/Patafoin/my-bank-api/main/compose.example.yaml
openssl rand -hex 32   # generates a token: paste it as MYBANK_API_TOKEN in the file, keep it for Home Assistant
docker compose -f compose.example.yaml up -d
curl http://localhost:9931/api/v1/health
```

Multi-architecture image (amd64, arm64): `ghcr.io/patafoin/my-bank-api:<version>` or `:latest`. Schema migrations are applied automatically at start-up.

**Keep the API on your local network.** Never expose it to the Internet. If Home Assistant runs on the same host with `network_mode: host`, publish the port on the loopback interface only: `"127.0.0.1:9931:8000"` instead of `"9931:8000"`, and use `http://127.0.0.1:9931` in the integration. Keep `9931:8000` when Home Assistant runs on another machine or in a container on another Docker network.

## Settings

| Variable | Default | Purpose |
|---|---|---|
| `MYBANK_API_TOKEN` | — | Token accepted by the API (created or updated at start-up, stored hashed). The simplest way to give Home Assistant access. Removing the variable revokes it at the next start |
| `MYBANK_DATA_DIR` | `/data` | Folder of the `my_bank.sqlite` database |
| `MYBANK_BACKUP_DIR` | `/backups` (`/data/backups` in the Home Assistant app) | Folder of the nightly snapshots |
| `MYBANK_BACKUP_HOUR` | `3` | Local hour of the nightly backup |
| `MYBANK_BACKUP_KEEP_DAILY` / `_MONTHLY` | `14` / `12` | Rotation |
| `MYBANK_JOBS_ENABLED` | `true` | Daily jobs (generation of scheduled transactions, backup) |
| `MYBANK_DOCS` | `false` | Interactive documentation `/docs`, `/redoc` and `/openapi.json`. Off by default because these pages are readable without a token (they describe the API, not your data). Set `true` to browse them |

The container drops root privileges by itself (user `mybank`, uid 1000); `user: "1000:1000"` in compose works as well.

## Command line

```bash
docker exec my-bank-api my-bank token create ha     # prints the token once
docker exec my-bank-api my-bank token list
docker exec my-bank-api my-bank token revoke ha
docker exec my-bank-api my-bank backup              # consistent SQLite snapshot now
```

Backups: a consistent snapshot (SQLite backup API) at start-up if there is none for the day, then every night; 14 daily + 1 per month for 12 months. Copy the `backups` folder, not the live database.

## Concepts

- **Amounts**: decimal strings in the API (`"-14.80"`, a comma is accepted on input), integer cents in the database.
- **Transaction state**: `0` not cleared, `1` cleared, `2` reconciled.
- **Profiles** (`/profiles`): separate sets of accounts, categories, classes and payees (no access control, just separate views). Every database has at least one; existing data goes to the first one (`Default`, renamable). Creations take an optional `profile_id` (default: the first profile, ordered by `position` then id), lists accept a `profile_id` filter (also on transactions, schedules, upcoming occurrences and budgets, through their account). A transaction, schedule, transfer or budget may only reference payees, categories, classes and accounts of its account's profile (422 otherwise). Names are unique per profile. A profile is deleted only when empty, or with all its data (`DELETE /profiles/{id}?with_data=true`: accounts, transactions including reconciled ones, attachments, schedules, budgets, categories, classes, payees); never the last one. `GET /profiles` gives the counts of each profile, transactions included. Payment methods and shared expenses are common to all profiles.
- **Accounts**: a currency (ISO 4217, e.g. EUR, USD, GBP; defaults to EUR), one per profile can be `is_default` (preselected wherever an account is chosen; setting a new one clears the previous).
- **Three balances per account**: `total` (every transaction, including future-dated ones, unless `date` is given), `pointed` (states 1 and 2), `reconciled` (state 2). The opening balance is included in all three.
- **Reconciled transactions stay editable** (amount, date, account and splits included: the reconciled balance follows); only deleting one is refused (409) until it is un-reconciled.
- **Splits**: every transaction has at least one line; their sum equals the amount.
- **Transfers**: two twin transactions (`transfer_peer_id`); amount and date follow from one leg to the other, the cleared state stays per leg. Refused (422) between two accounts of different currencies: the app never converts.
- **Categories**: unlimited tree, typed `income` / `expense` / `savings` (inherited from the root). **Classes**: a second classification axis, also a tree.
- **Scheduled transactions** (`/schedules`): a repetition rule (first date, every N days / weeks / months / quarters / years, ending never / on a date / after N occurrences) and a transaction template (payee, payment method, category, class, or a transfer to another account). Mode `periodic` (fixed amount) or `installments` (finite plan, one amount — and optionally one date — per occurrence, `PUT /schedules/{id}/occurrences`). Dates are computed from the first occurrence (31 January → 28/29 February → 31 March). Occurrences are generated at start-up, every night and on creation, when their date ≤ today + `lead_days`, never before `generate_from`; each one only once. An occurrence can be skipped, restored or entered early by hand. Optional `due_days`: each generated transaction gets a payment due date of its date + `due_days` days (0 = same day).
- **Months** (`/periods`): a profile's months may start on a day other than the 1st, for example payday. `PATCH /periods/settings` sets the rule (`start_day`, `previous_month`: January from 25 December to 24 January), `PUT /periods/starts/{month}` gives one month its own start date (`start: null` removes it), `GET /periods` returns the rule, those dates and the previous, current and next month. Budget reports follow; by default, calendar months.
- **Budgets** (`/budgets`): one budget per account and month range (no overlap), a categories × months grid (`PUT /budgets/{id}/lines`), copy to a new period, planned / actual / variance report. Planned amounts are positive in the natural direction of the category; a category's figures include its sub-categories; a positive variance is favourable.
- **Bulk move** (`POST /{accounts|categories|classes|payees}/{id}/move`, `{"target_id": …}`): every transaction and schedule of an item moves to another one. Accounts and payees expose a `transaction_count`.
- **Shared expenses** (`/shared-accounts`, independent from bank accounts): participants (at least two), expenses (who paid, positive amount, date, label). Each share = total ÷ participants, remaining cents going to the biggest payers; next payer = whoever paid least; settlement = at most n − 1 transfers. Closing (`PATCH {"closed": true}`) freezes the account; it can be reopened.
- **Payment due date** (`due_date`, optional, null by default): a transaction past its due date and not yet pointed is unpaid; `GET /transactions?due_before=…&state=0` lists the unpaid ones due by that date.
- **Attachments** (`PUT`/`DELETE /transactions/{id}/attachment`, `GET .../attachment/content`): one per transaction, either a link or a file (base64 on input, 10 MiB max, stored in the database); replacing one removes the previous one.

## API

Prefix `/api/v1`, header `Authorization: Bearer <token>` on everything but `/health`. Interactive documentation: `/docs` (descriptions in French), with `MYBANK_DOCS=true` (option **docs** in the Home Assistant app).

Error messages follow the `Accept-Language` header: `en`, `fr` or `de` (English for any other language, French when the header is absent). The Home Assistant integration sends the language of Home Assistant. Translations live in `src/my_bank_api/i18n_messages.py`, keyed by the French text passed to `tr()`; a test checks that every message has an English and a German version.

## Import from MS Comptes Bancaires

`POST /api/v1/import/ms` with the QIF exports and the payee CSV, base64-encoded; `dry_run` is `true` by default (the report is computed, nothing is saved). Only into empty accounts. Command-line equivalent:

```bash
docker cp payees.csv my-bank-api:/tmp/ && docker cp checking.qif my-bank-api:/tmp/
docker exec my-bank-api my-bank import-ms --payees /tmp/payees.csv "Checking=/tmp/checking.qif"            # dry run
docker exec my-bank-api my-bank import-ms --apply --payees /tmp/payees.csv "Checking=/tmp/checking.qif"    # for real
```

## Bank statement import

Into an **existing** account, as often as you like (unlike the MS Comptes Bancaires import above, a migration into empty accounts).

- **Formats**: CSV (delimiter, header, date format, decimal separator and columns guessed — date, signed amount or debit/credit columns or a direction column such as `D`/`C` or `Af`/`Bij`, description, payee, bank reference — or given in `csv`; the mapping used is remembered for the account), OFX/QFX, CAMT.053 (ISO 20022, booked entries only), MT940 (`/NAME/…/REMI/…` and `?20…?32` details recognised) and QIF. The format is detected from the content and the file name. XML with a DTD or entities is refused.
- **`POST /import/bank/preview`** (`account_id`, `content_base64`, optional `filename`, `format`, `csv`, `match_days`): nothing is saved. Each line gets a status: `duplicate` (already imported into this account: identified by the bank's reference, otherwise by a fingerprint of date, amount and description, identical lines of one file being ranked), `match` (a transaction entered by hand — never imported — with the same amount and a date at most `match_days` days before or after: it will be completed and cleared instead of duplicated; other candidates are listed) or `new`, with a suggested payee and category. A line with the same amount as a transaction already imported from **another file** (for instance the OFX then the CSV of the same statement, whose identifiers differ), dated at most `match_days` days apart, is a likely duplicate: `duplicate` with `probable: true`, skipped by default but it can still be created. For every line that matches an existing transaction, `match` gives it (description, payee, category). When the CSV columns can't be guessed, the preview answers with `error` and the columns read, to choose them.
- **Suggestions**: the bank's description is kept on every imported transaction (`bank_label`), with a key that drops words containing digits (dates, invoice and card numbers) and words added by banks (`CB`, `PRLV`, `SEPA`, `VIR`, `PAYPAL`…): `PRLV SEPA ACME ENERGY INV 12345` and `… INV 98765` share the key `ACME ENERGY`. A new line takes the payee and category of the latest transaction with the same key, otherwise of a close key (same first word, or most words in common), otherwise of an existing payee whose name appears in the description; failing that, the counterparty name given by the bank becomes a new payee. Correcting an imported transaction is therefore remembered for the next import.
- **`POST /import/bank`**: same fields plus `decisions` (per line: `create` with `payee_id`/`payee_name`, `category_id`, `label`; `match` with `transaction_id`; `skip`) and `state` (of the created transactions, cleared by default). Lines not listed follow the preview. Returns the import batch.
- **`GET /import/batches`**, **`DELETE /import/batches/{id}`**: list and undo imports (created transactions deleted, completed ones put back as they were; refused once one of them has been reconciled).
- **`GET`/`PATCH /import/settings`**: `match_days` (7 by default, 0 to 60).
- If the file gives a closing balance (OFX, CAMT.053, MT940), the preview compares it with the cleared balance the account will have after the import.
- The preview also lists, in `unmatched`, the account's transactions between the first and the last date of the statement that no line of the file matches (a duplicate entered by hand, a transaction cleared before the bank posted it, a mistyped amount): when the whole statement is already in the account but the balance does not match, the difference is there.

## Balance adjustment

`POST /api/v1/accounts/{id}/adjust-balance` (`balance`, optional `date` — today by default —, `basis` `total` or `pointed`, `label`, `state`, `category_id`, `payee_name`): records a transaction for the difference between the balance you see (statement, banking app) and the balance computed at that date. Nothing is created when they already match. For an account whose transactions can't be imported (prepaid card, cash), or a last difference that nothing explains.

## Demo data

`scripts/demo_data.py` fills an **empty** instance with fictitious data (accounts, four months of transactions, schedules, a budget, shared expenses), in English, French or German. Standard library only:

```bash
python3 scripts/demo_data.py --url http://localhost:9931 --token <token> --lang en
```

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q             # fast tests
.venv/bin/python -m pytest -q -m slow -s  # load test, 100,000 transactions
.venv/bin/ruff check src tests scripts
```

New schema migration (after changing `models.py`):

```bash
.venv/bin/python -c "from alembic import command; from my_bank_api.migrate import alembic_config; \
command.upgrade(c := alembic_config('sqlite:////tmp/gen.sqlite'), 'head'); \
command.revision(c, message='description', autogenerate=True, rev_id='0004')"
```

Release: bump the version in `pyproject.toml` and `src/my_bank_api/__init__.py`, tag `vX.Y.Z`: GitHub Actions publishes the image; then set the same version in the app's `config.yaml` ([ha-addons](https://github.com/Patafoin/ha-addons)).

## License

MIT
