# Setup

## Requirements

- Python 3.11+
- PostgreSQL with the schema already created (see [Database Schema](database_schema.md)); the router does not run migrations
- Redis for the prefix cache
- One or more OpenAI-compatible upstream services (`/v1/chat/completions`, `/v1/models`, `/v1/embeddings`)

Python packages are listed in `requirements.txt`; gunicorn is included.

## Install

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Configure

Copy the sample configuration and edit the database, Redis and port sections (the local copy is git-ignored):

```bash
cp config.yaml config.local.yaml
export LLM_ROUTER_CONFIG=$PWD/config.local.yaml
```

Every key and its default is listed in [Configuration](configuration.md). The most common overrides are also available as environment variables (`DB_HOST`, `DB_PORT`, `REDIS_PORT`, `HTTP_PORT`, `VIP_PORT`, …).

## Prepare the database

`manage.py` takes the environment name (`prod` or `test`) as its first argument; it selects the default database port (`5431` / `5432`) and is required for every command.

```bash
python manage.py test init_db                      # connectivity and the core tables
python manage.py test check_db_schema --dry-run    # full diff against router/models.py
python manage.py test check_db_schema --fix        # apply the DDL (run the dry-run first)
```

`check_db_schema` creates missing tables, columns, constraints and indexes, drops extras the models do not declare, and recreates drifted index definitions. Indexes are created `CONCURRENTLY` on PostgreSQL.

Seed the routing and serving models as described in [Auto Routing](auto_routing.md#database-setup) and register servers with `POST /api/add_server` or directly in `servers`.

## Run the test suite

```bash
USE_SQLITE_FOR_TESTS=1 python -m pytest tests
```

See [Tests](tests.md).

## Run locally with the Django dev server

```bash
python manage.py test runserver 0.0.0.0:8001
```

Health check:

```bash
curl http://localhost:8001/healthy
# {"status": "healthy"}
```

The dev server has no `gunicorn.socket`, so client-disconnect tracking is disabled; use gunicorn to exercise that path.

## Run with gunicorn

Gunicorn is the recommended way to run the router. Both start scripts bind two ports (HTTP and VIP), load `config.yaml` unless `LLM_ROUTER_CONFIG` is set, and bring up a local Redis when `REDIS_HOST` is local (first the systemd service for the default port, then `redis-server` under `nohup`; runtime files go to `.runtime/redis-prod` or `.runtime/redis-test`).

| | `./start_prod.sh` | `./start_test.sh` |
|---|---|---|
| HTTP port | `8001` | `9000` |
| VIP port | `8008` | `9001` |
| Database port | `5431` | `5432` |
| Redis port | `6379` | `6380` |
| Workers × threads | `8` × `64` | `1` × `8` |
| Request log path | `/data/router_log` | `.logs/requests` |
| Verbose request logging | off | on (`user_request` event with the full body as pretty JSON) |
| Worker recycling | `--max-requests 3000 --max-requests-jitter 3000` | — |

Both use `--worker-class gthread --timeout 3720 --graceful-timeout 3960` and log to stdout/stderr. Every value can be overridden:

```bash
DB_HOST=127.0.0.1 \
DB_PORT=5433 \
REDIS_PORT=6381 \
LLM_ROUTER_CONFIG=/path/to/config.yaml \
LLM_ROUTER_LOG_PATH=/data/router_log \
GUNICORN_WORKERS=4 \
GUNICORN_THREADS=16 \
./start_prod.sh
```

Equivalent production command:

```bash
gunicorn router_project.wsgi:application \
  --bind 0.0.0.0:8001 \
  --bind 0.0.0.0:8008 \
  --workers 8 \
  --threads 64 \
  --worker-class gthread \
  --timeout 3720 \
  --graceful-timeout 3960 \
  --max-requests 3000 \
  --max-requests-jitter 3000 \
  --access-logfile - \
  --error-logfile -
```

The `gthread` worker is required: client-disconnect tracking reads the gunicorn socket and closes the upstream LLM connection when the client goes away, so the upstream stops the abandoned request when it observes the closed connection. The WSGI entrypoint validates database connectivity on boot, and `apps.ready()` refuses to start when `proxy.stale_processing_minutes` is shorter than `stream_total_timeout_seconds` plus five minutes.

## First request

```bash
curl -i http://localhost:8001/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer <employee-apikey>' \
  -d '{"model":"test-model","messages":[{"role":"user","content":"hi"}]}'
```

Without an api key the request is admitted by client IP: the `ips` row is created on first sight and the department / whitelist permission chain applies (see [Configuration](configuration.md#admission) and [Database Schema](database_schema.md#core-access-tables)).
