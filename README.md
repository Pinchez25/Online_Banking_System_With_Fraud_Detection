A Django-based online banking system with user authentication, account management, money transfers, transaction
workflows, real-time notifications, and fraud detection powered by a machine learning model

## Overview

This is a full-stack banking web application built with Django. It provides a simple digital banking experience
for customers to:

- register and manage personal accounts
- log in securely and update profile details
- deposit and withdraw funds
- send money to other users
- view dashboard summaries and recent transactions
- receive notifications and alerts

## Tech Stack

- Python 3.14+
- Django 6+
- PostgreSQL
- Redis (cache, Channels, Celery broker, behavioural profiles)
- Apache Kafka (KRaft) with a transactional outbox
- Celery (outbox relay, model-training DAG)
- Django Channels, served by Gunicorn with Uvicorn workers; WhiteNoise for static files
- RustFS (S3-compatible object storage) through django-storages for uploads
- Infisical (self-hosted local secrets manager)
- HTML, CSS, JavaScript
- scikit-learn (HistGradientBoosting), pandas, PyArrow; trained on PaySim

## Key Features

- Customers and bank accounts are separate: a customer signs in once and can hold several bank accounts (savings or
  current), each with its own number, balance, cards and history. An account can have more than
  one holder. Pages and money forms work on the account the customer picks from their accounts strip.
- Know your customer (KYC): after signing up, a customer submits their ID document, date of birth, KRA PIN,
  address, occupation, source of funds, income band and politically-exposed status, uploads their ID
  document and a photo of themselves holding it, and picks a savings or current account. Staff approve it with a risk
  rating (opening that account), ask
  for changes, or reject it. Only open accounts can transact; the bank can freeze or close an account.
- More accounts: verified customers open further personal accounts themselves, up to
  `BANK_ACCOUNTS_MAX_PER_CUSTOMER` (default 5). A joint account needs the invited customer to agree, then a
  staff decision; both then hold it.
- Joint account mandates: the invitation says who signs for withdrawals and transfers, either holder alone,
  both together, or either up to a limit and both above it. A payment that needs both waits for the other
  holder to approve or decline it (the one who asked can cancel it), and only then goes to fraud screening.
  Either holder can tighten the mandate at once; loosening it needs the other to agree. A loan on a joint
  account, which both would owe, always waits for the other holder before the bank reviews it; either holder
  may repay it. Payments and loan applications left unanswered lapse after `JOINT_ACCOUNTS_CO_SIGN_HOURS`
  (default 72).
- Closing an account: a holder closes an empty account with nothing in progress (no balance, loan, payment
  or reversal case), and its cards are cancelled. A joint account closes only when the other holder agrees.
- Profile management with next-of-kin data
- Dashboard with live balance, monthly change, spending breakdown, open requests and loan status
- Deposits, withdrawals (no card needed) and transfers to an account number, including between
  a customer's own accounts
- Virtual debit cards on request: a holder picks one of their open accounts and the card is active at once,
  one live card per holder per account (joint holders each get their own). Freeze, unfreeze or cancel and
  replace a card instantly; blocked customers can still freeze theirs but get no new ones
- Beneficiaries: saved payees with one-tap "send again"
- Transaction history with filters and pagination; CSV and PDF export of the filtered set
- Monthly PDF statements with opening, running and closing balances
- Loans: apply, staff approval and disbursement, fixed amortised instalments, repayments from balance
- Session security: 5-minute idle timeout with a warning and "stay signed in", 8-hour absolute limit,
  sign-out when the browser closes, one active session per customer
- Real-time fraud screening of every deposit, withdrawal and transfer, with a staff review queue
- Reversals as cases, not one-click undos: the disputed money is held on the account that would return it, a
  transfer's recipient agrees or disputes, and the bank decides disputes (see [Reversals](#reversals))
- Real-time notification centre with read/unread tracking
- Back office on Django Unfold (`/admin/`): operations dashboard, approval and manual-review queues with one-click
  approve/reject, model version activation
- Email-based authentication and password reset support
- Docker Compose stack: PostgreSQL, Redis, Kafka, Kafka UI, Mailpit and RustFS

## Architecture

Money never moves on request. Every deposit, withdrawal and transfer is screened by an
event-driven fraud pipeline first, then waits for staff approval.

```mermaid
flowchart TD
    customer([Customer]) --> view[Django view] --> request["request_transaction()"]
    subgraph atomic [One database transaction]
        transaction["Transaction (SCREENING)"]
        outbox[OutboxEvent]
    end
    request --> transaction & outbox
    outbox -- " on_commit + beat sweep (Celery) " --> requested[["Kafka: bank.transactions.requested.v1<br/>(key = account id)"]]
    requested --> profile
    subgraph scorer [Consumer group: fraud-scorer]
        profile[Redis behavioural profile] --> features[Features]
        features --> model[HistGradientBoosting]
        features --> rules[Behavioural rules]
        model & rules --> score[Noisy-OR risk score]
    end
    score -- " RiskAssessment + OutboxEvent " --> decisions[["Kafka: fraud.decisions.v1"]]
    decisions --> screening["Consumer group:<br/>bank-screening"] --> decision{Decision}
    decision -- " allow / review " --> pending["PENDING (approval queue)"]
    decision -- block --> rejected["REJECTED + account restricted + alert/email"]
```

- **Transactional outbox** (`events/`): an event is published if and only if its business
  change committed. A Celery relay drains it with `SELECT … FOR UPDATE SKIP LOCKED`.
- **At-least-once with idempotent consumers**: offsets commit after handling; scoring and decision
  application are no-ops on redelivery. Poison messages go to `<topic>.dlq` after retries.
- **Behavioural profiles** (`fraud/profiles.py`): per-account Redis hashes, 24h sliding-window
  sorted sets and payee graphs. One pipelined round trip per score.
- **Behavioural rules** (`fraud/rules.py`): velocity burst, amount spike (z-score against the
  account's own history), account drain in one payment or several within 24 hours, large first payment to a
  new payee, payments to several new payees in a day, a dormant account waking up, unusual hour, pass-through
  (mule cash-out), recipient fan-in, and cash structuring (deposits kept under
  `FRAUD_CASH_REPORTING_THRESHOLD` that add up past it). Combined with the model by noisy-OR.
  One rule escalates to *manual review*; several firing together, or the model's high-precision band, block.
  `tests/unit/test_fraud_scenarios.py` plays common fraud patterns and ordinary banking through the engine.
- **Fraud hold**: a block restricts the account's holders instead of closing anything. A blocked customer
  stays signed in with read-only access and can still receive deposits. Withdrawals, transfers and loan
  repayments from any account they hold are refused, and pending payments touching those accounts wait
  under *On hold* in the admin until the block is lifted or they are rejected.
- **Permanent record**: transactions and fraud assessments are never deleted. A Postgres trigger
  refuses the delete, accounts with ledger history are protected from deletion, and the admin offers
  no delete. A customer's instruction is never edited; staff only approve or reject it. An approved
  deposit, withdrawal or transfer is corrected with **Reverse**, which posts the opposite movement
  linked to the original with a required reason. Both rows stay visible to staff and the customer.
- **Card numbers** (`bank/services/card_vault.py`): stored encrypted with `CARD_ENCRYPTION_KEY`
  (Fernet), alongside the last four digits for display and a keyed digest that keeps numbers unique.
  Customers see the masked number. *Show card details* asks for their password, then shows the full
  number and expiry for `CARD_DETAILS_VISIBLE_SECONDS` (default 60) with a copy button. Every attempt
  is logged on the card in the admin, attempts are capped at `CARD_DETAILS_MAX_ATTEMPTS_PER_HOUR`
  (default 5), a success alerts the customer, and frozen cards and restricted accounts show nothing.
- **One feature contract** (`fraud/features.py`): training (vectorised over 6.3M PaySim rows) and
  serving (one event against Redis) produce the same raw signals and share the same feature code.
  `fraud.tests.test_parity` asserts they agree exactly.
- **Model registry** (`FraudModelVersion`): champion/challenger promotion on test PR-AUC, one active
  model, hot-reloaded by scorers. Admin can roll back with one action.

```text
events/      outbox, Kafka/inline bus, consumer runner, contracts, topics
fraud/       profiles, rules, engine, registry, Kafka handlers, training pipeline + Celery DAG
bank/        ledger models, request/approval/screening services, views, admin
accounts/    users, profiles, KYC, auth, session limits
ml/data/     PaySim CSV (git-ignored)      ml/artifacts/  parquet cache + model runs (git-ignored)
```

## Dataset

[PaySim](https://www.kaggle.com/datasets/ealaxi/paysim1): 6.3M simulated mobile-money transactions.
Save the CSV as `ml/data/paysim.csv`. PaySim types map onto the bank's: `CASH_IN`→deposit,
`CASH_OUT`/`PAYMENT`/`DEBIT`→withdrawal, `TRANSFER`→transfer.

## Local Development Setup

```bash
uv sync
uv run pre-commit install            # ruff, hygiene, lockfile and migration checks on every commit
cp .env.infisical.example .env.infisical
chmod 600 .env.infisical
# Fill INFISICAL_ENCRYPTION_KEY with `openssl rand -hex 16` and INFISICAL_AUTH_SECRET with `openssl rand -base64 32`.
# Fill INFISICAL_DB_PASSWORD with `openssl rand -hex 32` (hex avoids URL-encoding issues).
docker compose --env-file .env.infisical -f docker-compose.infisical.yml up -d
```

Infisical's local Compose stack is separate from the bank's supporting services. It pins the Infisical
image version, reuses only images already present locally (`pull_policy: missing`), persists its own
PostgreSQL and Redis data, and exposes the web UI only on `127.0.0.1:8081`. This local setup is for
development, not a production deployment. For production, follow Infisical's
[self-hosting guidance](https://infisical.com/docs/self-hosting/deployment-options/docker-compose) and
[production hardening guide](https://infisical.com/docs/self-hosting/guides/production-hardening).

Open `http://localhost:8081` and create the first administrator. If you set an
`INFISICAL_INSTANCE_SETUP_TOKEN`, provide it during the first-admin setup. Then link this repository to
an Infisical project:

```bash
infisical login --domain=http://localhost:8081
infisical init
```

In the project's `dev` environment, store the application's variables at the root secret path (`/`). On a
fresh instance, this seeds them with development values:

```bash
infisical secrets set --env=dev \
  DJANGO_SETTINGS_MODULE=Online_Banking_System.settings.dev \
  SECRET_KEY="$(openssl rand -base64 48)" \
  CARD_ENCRYPTION_KEY="$(openssl rand -base64 32 | tr '+/' '-_')" \
  ALLOWED_HOSTS=localhost,127.0.0.1 CSRF_TRUSTED_ORIGINS=http://localhost:8000 \
  POSTGRES_DB=bank POSTGRES_USER=postgres POSTGRES_PASSWORD="$(openssl rand -hex 16)" \
  POSTGRES_HOST=127.0.0.1 POSTGRES_PORT=5433 DB_CONN_MAX_AGE=60 \
  REDIS_URL=redis://127.0.0.1:6380/0 CHANNEL_REDIS_URL=redis://127.0.0.1:6380/1 \
  CELERY_BROKER_URL=redis://127.0.0.1:6380/2 CELERY_RESULT_BACKEND=redis://127.0.0.1:6380/3 \
  FRAUD_PROFILE_REDIS_URL=redis://127.0.0.1:6380/4 FRAUD_ALERT_EMAIL=fraud-ops@example.com \
  EMAIL_HOST=localhost EMAIL_PORT=1025 EMAIL_USE_TLS=False DEFAULT_FROM_EMAIL=no-reply@example.com \
  EVENT_BUS=kafka KAFKA_BOOTSTRAP_SERVERS=127.0.0.1:9094 \
  BANK_NAME="Demo Bank" BANK_LEGAL_NOTICE="Registered in Kenya." BANK_SUPPORT_EMAIL=support@example.com \
  BANK_SUPPORT_PHONE="+254 20 000 0000" BANK_CURRENCY=KES TIME_ZONE=Africa/Nairobi \
  ALLOW_SELF_APPROVAL=false \
  RUSTFS_ACCESS_KEY="bank-$(openssl rand -hex 8)" RUSTFS_SECRET_KEY="$(openssl rand -hex 20)"
```

`EVENT_BUS=inline` runs event handlers in-process without Kafka. `BANK_*` values seed the back-office bank
profile on first use, and `BANK_CURRENCY` is fixed per deployment because amounts are stored without a
currency. Do not reuse development values for production.
`infisical init` creates `.infisical.yaml`, which contains the project ID but no secrets. It is ignored
here because each workstation runs its own local Infisical instance; commit it only when the project
uses a shared Infisical instance. Keep the generated `.env.infisical` file private; back up Infisical's
persistent data and `INFISICAL_ENCRYPTION_KEY` together. The first startup runs database migrations
and may take a few minutes before the web UI is ready.

Run the app's supporting services and processes through the CLI so their environment variables come
from Infisical. `infisical secrets-manager run` injects values into the command and its child processes;
the application reads them as normal environment variables:

```bash
infisical secrets-manager run --env=dev -- docker compose up -d
infisical secrets-manager run --env=dev -- uv run bank_manage migrate
infisical secrets-manager run --env=dev -- uv run bank_manage kafka_topics
infisical secrets-manager run --env=dev -- uv run bank_manage train_fraud_model --inline  # ~3-5 min
infisical secrets-manager run --env=dev -- uv run honcho start
```

For non-local workloads, use a dedicated machine identity with read-only access to only the required project
environment, and provide its short-lived credentials through the deployment platform's secret store.
See Infisical's [local development guide](https://infisical.com/docs/documentation/guides/local-development)
and [CLI run reference](https://infisical.com/docs/cli/reference#secrets-manager-run), plus
[machine identity guidance](https://infisical.com/docs/documentation/platform/identities/machine-identities).

| Process          | What it does                                                                                                                              |
|------------------|-------------------------------------------------------------------------------------------------------------------------------------------|
| `web`            | Gunicorn + Uvicorn workers (HTTP, WebSockets; auto-reload with development settings), :8000                                               |
| `worker`         | Celery default queue: outbox relay                                                                                                        |
| `ml_worker`      | Celery `ml` queue, concurrency 1 (memory-bound training)                                                                                  |
| `beat`           | Outbox sweep every 10s, published-outbox purge hourly, unanswered reversals to review every 5 min, lapsed co-holder requests every 15 min |
| `flower`         | Read-only Celery task monitor (arguments and results redacted), 127.0.0.1:5555                                                            |
| `fraud_scorer`   | `run_consumer fraud-scorer`                                                                                                               |
| `bank_screening` | `run_consumer bank-screening`                                                                                                             |

No Kafka handy? Set `EVENT_BUS=inline` and handlers run in-process after commit (tests use this).
Set `DJANGO_SETTINGS_MODULE` explicitly for every process: use `Online_Banking_System.settings.dev`,
`Online_Banking_System.settings.prod`, or `Online_Banking_System.settings.test`.

## Languages and translations

The site supports English and Kiswahili. Django selects the browser's preferred supported language until a user
chooses one in the shared language selector at the bottom of the page (shown below the sign-in form on authentication
screens); that choice is saved using Django's language cookie and is used on later visits.

To update the Kiswahili catalogue, install GNU gettext, then run:

```bash
uv run bank_manage makemessages -l sw
# Translate msgstr values in locale/sw/LC_MESSAGES/django.po
uv run bank_manage compilemessages -l sw
```

Run `uv run bank_manage compilemessages -l sw` in the deployment build/release step as well; compiled `.mo`
catalogues are generated and are not checked into the repository.

### Training as a Celery DAG

```mermaid
flowchart LR
    prepare[prepare_dataset] --> frame[build_frame]
    frame --> balanced["train_candidate(hgb_balanced)"]
    frame --> hgb["train_candidate(hgb)"]
    frame --> logreg["train_candidate(logreg)"]
    balanced & hgb & logreg --> select[select_and_register]
```

```bash
uv run bank_manage train_fraud_model --wait     # dispatch to the `ml` queue
uv run bank_manage rebuild_fraud_profiles       # rebuild Redis profiles from the ledger
```

Thresholds come from validation data: *review* maximises F2 (recall-weighted) and *block* is the
lowest score with at least 97% precision. Metrics are reported on an untouched, out-of-time test split.

## Development Data and Fraud Simulation

With development settings selected, starting the web server (`gunicorn` or `honcho start`) migrates the database and
seeds five customers: four verified, with open accounts, balances, a virtual card and beneficiaries (Amina also has
a current account), and Zawadi, whose KYC waits for review. Juma has invited Wanjiku to a joint account,
which waits for a staff decision. Amina and Kamau share joint savings that either may sign for up to 20,000:
Kamau's loan application on it and his 30,000 transfer to Juma both wait for Amina (sign in as Amina, then open
Loans and Accounts). Wanjiku has asked to close the empty account she shares with Kamau, which waits for him.
Every KYC record carries sample documents. Run `uv run bank_manage seed_dev_data` to
seed manually; it is idempotent. Every
seeded user's password is `Passw0rd!dev` (e.g. `amina@example.com`).

To watch a fraudulent transaction get blocked, run a scenario through the real screening pipeline:

```bash
uv run bank_manage simulate_fraud takeover   # whole balance to a new empty account: flagged by the model
uv run bank_manage simulate_fraud mule       # mule cash-out: flagged by behavioural rules alone, no model needed
```

Add `--in-process` to screen without Kafka and the workers running. The command prints the decision,
risk and model scores and the rules that fired, then the victim's credentials so you can sign in and
see the blocked account.

## Exploring the Model

`notebooks/fraud_training.py` is a [marimo](https://marimo.io) notebook that walks through training
with the project's own code: the dataset, features, candidate models, precision-recall curves,
thresholds, and feature importance. It reuses the cached dataset and the latest run's features.

```bash
uv run marimo edit notebooks/fraud_training.py
```

## Running Tests

Tests use pytest with factory_boy factories (`tests/factories.py`) and run against PostgreSQL only:
cache, channels, email, fraud profiles, Celery and the event bus are in-memory or eager
(`Online_Banking_System/settings/test.py`).

| Layer       | Directory           | What it covers                                                                    |
|-------------|---------------------|-----------------------------------------------------------------------------------|
| Unit        | `tests/unit`        | Pure logic: ledger, fraud rules and features, loan maths, status graph, documents |
| Integration | `tests/integration` | Services, views, admin, WebSockets and the event pipeline against the database    |
| End-to-end  | `tests/e2e`         | Customer journeys in a real browser (Playwright) against a live server            |

```bash
uv run pytest                      # everything, with a coverage report
uv run pytest -m unit              # or -m integration / -m e2e
uv run pytest -m "not e2e"         # skip the browser
uv run playwright install chromium # once, before the first e2e run
```

## Useful Commands

`bank_manage` is this project's management command (installed by `uv sync`), used in place of
`python manage.py`.

Create a superuser:

```bash
uv run bank_manage createsuperuser
```

Collect static files for production (WhiteNoise serves the compressed, hashed copies;
development settings serve the source files directly):

```bash
uv run bank_manage collectstatic --noinput
```

Run the web server on its own (settings in `gunicorn.conf.py`, overridable with `GUNICORN_BIND`,
`GUNICORN_WORKERS`, `GUNICORN_TIMEOUT` and `GUNICORN_LOG_LEVEL`):

```bash
uv run gunicorn
```

Run Django's system checks:

```bash
uv run bank_manage check
```

## Bank Configuration

Nothing about the bank's identity is hard-coded.

| What                                                       | Where                                                                                                                                  | Changeable at runtime                     |
|------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------|-------------------------------------------|
| Name, legal notice, support email and phone                | Back office → **Bank profile** (seeded from `BANK_NAME`, `BANK_LEGAL_NOTICE`, `BANK_SUPPORT_EMAIL`, `BANK_SUPPORT_PHONE` on first use) | Yes                                       |
| Currency code                                              | `BANK_CURRENCY`                                                                                                                        | No: amounts are stored without a currency |
| Time zone                                                  | `TIME_ZONE`                                                                                                                            | No                                        |
| Transaction limits, loan terms and rate, session timeouts  | `Online_Banking_System/settings/base.py`                                                                                               | No                                        |
| Reversal time limits, response window and open-request cap | `REVERSALS` in settings, overridable with `REVERSAL_*` env vars                                                                        | No                                        |
| Most accounts one customer may hold                        | `BANK_ACCOUNTS_MAX_PER_CUSTOMER`                                                                                                       | No                                        |

Templates read the profile as `{{ institution }}` and format amounts with `{{ amount|money }}`; Python code uses
`institution.services.get_institution()` and `format_money()`.

## Reversals

A posted transaction is never edited. It is undone by a linked reversal, and the reversal starts as a case
(`ReversalRequest`) that only moves money when the person who would give it back agrees, or when the bank rules on it.

1. **Time limit.** A customer can ask for a transfer back within 14 days of its approval, from the **Reversals**
   page. Staff can open a case on any deposit, withdrawal or transfer within 90 days.
2. **Hold.** Opening a case holds the amount (as much of it as is there) on the account that would return it.
   Held money still counts in the balance but cannot be spent. The database enforces
   `bank_balances >= held_balance`, so no code path can debit it.
3. **Recipient's answer.** A transfer's recipient has 48 hours to agree, which returns the money immediately, or to
   dispute it with an explanation. A dispute, or no answer, sends the case to the bank. Silence is never consent.
4. **Bank review.** Cases under review are in the back office under **Reversal requests** (filter "Needs a
   decision" or "Past its deadline"; the target is 10 days). The member of staff who decides must not be a party to
   the payment or the one who opened the case, and must record a reason. Ruling against the reversal releases
   the hold.
5. **Limits.** One open case per transaction; three open cases per customer, since each one freezes someone
   else's money. Reversals cannot be reversed, and loan postings are corrected from the loan.

If the money was spent before the case opened, the reversal recovers what is in the account, and both parties are
told about the shortfall.

## File Uploads and Object Storage

Uploads go to S3-compatible object storage through
[django-storages](https://django-storages.readthedocs.io/en/latest/backends/amazon-S3.html). In
development that is [RustFS](https://docs.rustfs.com/installation/docker/), the `rustfs` service in
`docker-compose.yml`: the S3 API is on `127.0.0.1:9000` and the web console on
`http://127.0.0.1:9001`. Static files are not stored there: WhiteNoise serves them from the app with
long-lived cache headers, which needs no bucket and no extra round trip.

| Bucket       | Storage alias | Holds                                                                | Signed URLs last                     |
|--------------|---------------|----------------------------------------------------------------------|--------------------------------------|
| `bank-media` | `default`     | Profile photos                                                       | `S3_MEDIA_URL_SECONDS` (default 900) |
| `bank-kyc`   | `kyc`         | KYC ID documents and selfies (versioned, so replaced files are kept) | `S3_KYC_URL_SECONDS` (default 120)   |

- Both buckets are private. RustFS creates them at start-up from `docker/rustfs/bootstrap/` and blocks
  every form of public access, so files are reached only through signed URLs that expire.
- Every uploaded image is decoded and re-encoded, which strips metadata such as location and refuses
  files that only claim to be images. Profile photos are shrunk to 300 px; documents to 2400 px.
  PDFs are accepted for ID documents. Uploads are capped at `UPLOAD_MAX_BYTES` (default 5 MB).
- Stored names are random (`kyc/<customer id>/<random>.jpg`), so they reveal nothing about the file.
- [django-cleanup](https://github.com/un1t/django-cleanup) deletes a stored file once nothing points at it:
  when it is replaced or cleared, or its row is deleted. It acts only after the transaction commits, so a
  rolled-back save keeps the file. KYC documents are exempt (`@cleanup.ignore`): identity records are kept
  for as long as the law requires, including documents a customer later replaced.
- Compose and the development settings share the RustFS credentials `RUSTFS_ACCESS_KEY` and
  `RUSTFS_SECRET_KEY` from Infisical. Without them, both fall back to development-only defaults (`rustfs-dev` /
  `rustfs-dev-secret`), and RustFS listens only on localhost.
- Seeding uploads sample KYC documents, so RustFS must be running before the web server starts.

Inspect the buckets with the MinIO client (`mc`); RustFS speaks the same S3 API:

```bash
infisical secrets-manager run --env=dev -- sh -c \
  'mc alias set bank http://127.0.0.1:9000 "${RUSTFS_ACCESS_KEY:-rustfs-dev}" "${RUSTFS_SECRET_KEY:-rustfs-dev-secret}"'
mc ls bank                        # bank-kyc, bank-media
mc ls --recursive bank/bank-kyc   # uploaded documents
mc anonymous get bank/bank-kyc    # private
```

## Environment Notes

- The app uses `EMAIL_HOST` and `EMAIL_PORT` for password reset messages and notifications.
- Mailpit is useful for local development because it captures outbound emails without sending them externally.
- Redis backs the cache, Channels, Celery and the fraud profiles (separate DB numbers).
- The user model is `accounts.User` (customers and staff); balances live on `bank.BankAccount`, linked to
  customers through `AccountHolder`.

## Production Considerations

Production processes must use `DJANGO_SETTINGS_MODULE=Online_Banking_System.settings.prod`. That profile requires
`SECRET_KEY`, `CARD_ENCRYPTION_KEY`, `ALLOWED_HOSTS`, `EMAIL_HOST`, `EMAIL_PORT`, `S3_ENDPOINT_URL`,
`S3_ACCESS_KEY_ID` and `S3_SECRET_ACCESS_KEY`, enables secure cookies, HTTPS redirects, and HSTS, and uses
Django's SMTP backend. The TLS proxy must replace `X-Forwarded-Proto` with the external request scheme. Set
`CSRF_TRUSTED_ORIGINS`, database SSL, Redis, Kafka, and mail provider values for the deployment. Keep
`CARD_ENCRYPTION_KEY` in the secret store and never change it without re-encrypting
stored cards: card numbers cannot be read without it. Create the `bank-media` and `bank-kyc` buckets (or set
`S3_MEDIA_BUCKET` and `S3_KYC_BUCKET`) with public access blocked; the S3 endpoint must be
reachable from customers' browsers, because signed URLs point at it. Keep `USE_TZ`
consistent across environments; changing it for an existing database requires a timestamp data review.

## License

This project is provided as a learning/demo application. Please check the repository or project owner for any licensing
details.

## Contributing

Contributions are welcome. For a clean workflow:

1. create a feature branch
2. make focused changes
3. run tests
4. open a pull request with a clear summary

## Troubleshooting

### Database connection errors

Verify PostgreSQL is running and that the `POSTGRES_*` values in Infisical match your local service configuration.

### Redis errors or WebSocket issues

Check whether Redis is available at the URL configured in `REDIS_URL` and `CHANNEL_REDIS_URL`.

### Emails not appearing

Use Mailpit at `http://localhost:8025` to inspect outbound messages during development.

### Missing environment variables

Run the command through `infisical secrets-manager run --env=dev -- ...`, and check that the environment holds
`DJANGO_SETTINGS_MODULE` and the values that settings profile reads.

---

For development and onboarding, this project is best run with `uv` and Docker to manage the Python environment and local
services cleanly.
