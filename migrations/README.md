# Database Migrations (Alembic)

Schema definitions live in `services/claims/models.py`. **Alembic is the only way to change a deployed schema.**
`init_db()` (`create_all`) exists for local demos and tests only; with `APP_ENV=production` the API never creates, alters
or seeds schema. It checks the database revision at startup and refuses to start (`SchemaNotReadyError`) if it is not at
head. `GET /ready` returns 503 until the revision matches.

```bash
# Generate a migration against the configured DATABASE_URL, then review it by hand
alembic revision --autogenerate -m "describe_change"

# Apply migrations (run as a separate deployment step BEFORE shifting traffic; a failure must stop the rollout)
alembic upgrade head

# Check that the models and migrations agree (CI runs this on PostgreSQL)
alembic check

# Roll back one revision
alembic downgrade -1
```

## What CI proves (PostgreSQL 16, `postgres-migrations` job)

- A fresh database upgrades to head, and `alembic check` reports no drift between models and migrations.
- Head can be rolled back one revision and re-applied.
- `tests/integration/test_migrations.py` upgrades from the previous revision with representative rows (claims, evidence,
  approvals, audit events, outbox events and idempotency keys) and checks they survive.
- The whole test suite runs on PostgreSQL (`TEST_DATABASE_URL`), not only SQLite. This already found column-length and
  insert-ordering bugs that SQLite hides.

## Rollback notes (irreversible or lossy steps)

- `e1f2a3b4c5d6`: downgrade drops `audit_checkpoints`, `delivery_attempts` and the audit `seq` numbers. Export signed
  checkpoints first if you need them. Outbox rows that were `published_mock` were set to `pending` and are not restored.
- `f3a4b5c6d7e8`: downgrade narrows three columns and fails if any stored value is longer than the old limit.

## Rules for new migrations

1. One logical change per revision, with a working `downgrade()` or a docstring that says why it cannot reverse.
2. Test on PostgreSQL, not only SQLite (SQLite ignores column lengths and foreign keys).
3. Never put demo data in a migration. Demo seeding (`scripts/seed_demo.py`) refuses to run when `APP_ENV=production`.
