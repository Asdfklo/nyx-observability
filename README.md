# Nyx Observability

Nyx-only observability for the Hermes Discord bot on Precision.

## What Runs

- `nyx-observability.service` on `127.0.0.1:8765`
- Prometheus on `127.0.0.1:9090`
- Grafana on `0.0.0.0:3001`
- PostgreSQL database `nyx_observability`
- node_exporter on `127.0.0.1:9100`
- postgres_exporter on `127.0.0.1:9187`

The Hermes/Nyx plugin writes JSONL events to:

`/home/charles/.hermes/profiles/nyx/observability/events.jsonl`

The sidecar ingests those events into PostgreSQL and exposes bounded-label Prometheus metrics. Discord user IDs and names are stored only in PostgreSQL, not as Prometheus labels.

## Data Model

Per-user usage is stored in PostgreSQL:

- `discord_users`
- `usage_events`
- `session_identities`
- `discord_user_daily_rollups`

Message text is not stored by default.

## Key URLs

- Grafana: `http://192.168.68.99:3001`
- Prometheus: `http://192.168.68.99:9090`
- Nyx metrics sidecar: `http://192.168.68.99:8765/metrics`
- Primary Qwen llama.cpp metrics: `http://192.168.68.99:8081/metrics`

Grafana login:

- Username: `charles`
- Password file on Precision: `/home/charles/services/nyx-observability/grafana-admin-password.txt`

## Notes

- The primary Qwen service already includes llama.cpp `--metrics`.
- DCGM exporter was not available from the CachyOS/Arch package repositories during setup, so the sidecar exposes lightweight NVIDIA metrics from `nvidia-smi`.
- Grafana user-facing per-Discord-user dashboards query PostgreSQL, not Prometheus, to avoid high-cardinality labels.
- On this CachyOS Grafana package, provisioning is read from `/var/lib/grafana/conf/provisioning`; files are also mirrored under `/etc/grafana/provisioning`.
- PostgreSQL local host access is hardened to `scram-sha-256`; `postgres` peer auth is preserved for local admin commands.
