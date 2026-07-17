#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

import psycopg

EVENT_LOG = Path(os.getenv("NYX_OBSERVABILITY_EVENT_LOG", "/home/charles/.hermes/profiles/nyx/observability/events.jsonl"))
OFFSET_FILE = Path(os.getenv("NYX_OBSERVABILITY_OFFSET_FILE", "/home/charles/.hermes/profiles/nyx/observability/events.offset"))
SCHEMA_FILE = Path(os.getenv("NYX_OBSERVABILITY_SCHEMA", "/home/charles/services/nyx-observability/sql/schema.sql"))
DATABASE_URL = os.getenv("NYX_OBSERVABILITY_DATABASE_URL", "postgresql://nyx_observability@/nyx_observability")
ROLLUP_INTERVAL_SECONDS = int(os.getenv("NYX_OBSERVABILITY_ROLLUP_INTERVAL_SECONDS", "300"))
POLL_SECONDS = float(os.getenv("NYX_OBSERVABILITY_POLL_SECONDS", "1.0"))

registry = CollectorRegistry()

discord_messages_total = Counter(
    "hermes_discord_messages_total",
    "Discord messages accepted by Nyx after bot/self filtering.",
    ["channel_type"],
    registry=registry,
)
llm_requests_total = Counter(
    "hermes_llm_requests_total",
    "Nyx LLM requests.",
    ["model", "status", "component", "endpoint"],
    registry=registry,
)
llm_tokens_total = Counter(
    "hermes_llm_tokens_total",
    "Nyx LLM tokens.",
    ["model", "token_type"],
    registry=registry,
)
llm_request_duration_seconds = Histogram(
    "hermes_llm_request_duration_seconds",
    "Nyx LLM request duration.",
    ["model", "status", "endpoint"],
    buckets=(0.5, 1, 2.5, 5, 10, 20, 40, 80, 160, 320, 640),
    registry=registry,
)
llm_tokens_per_second = Gauge(
    "hermes_llm_tokens_per_second",
    "Last observed Nyx LLM tokens per second.",
    ["model", "endpoint"],
    registry=registry,
)
tool_calls_total = Counter(
    "hermes_tool_calls_total",
    "Nyx tool calls.",
    ["tool_name", "status", "component"],
    registry=registry,
)
tool_duration_seconds = Histogram(
    "hermes_tool_duration_seconds",
    "Nyx tool call duration.",
    ["tool_name", "status"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 180, 600),
    registry=registry,
)
active_requests = Gauge(
    "hermes_active_requests",
    "Nyx active requests best-effort gauge.",
    ["component"],
    registry=registry,
)
queue_depth = Gauge(
    "hermes_queue_depth",
    "Nyx queue depth best-effort gauge.",
    ["component"],
    registry=registry,
)
errors_total = Counter(
    "hermes_errors_total",
    "Nyx observed errors.",
    ["component", "status"],
    registry=registry,
)
last_success_timestamp_seconds = Gauge(
    "hermes_last_success_timestamp_seconds",
    "Unix timestamp of last successful Nyx event.",
    ["component"],
    registry=registry,
)

gpu_memory_used_bytes = Gauge("nyx_gpu_memory_used_bytes", "NVIDIA GPU used memory.", ["gpu", "name"], registry=registry)
gpu_memory_total_bytes = Gauge("nyx_gpu_memory_total_bytes", "NVIDIA GPU total memory.", ["gpu", "name"], registry=registry)
gpu_temperature_celsius = Gauge("nyx_gpu_temperature_celsius", "NVIDIA GPU temperature.", ["gpu", "name"], registry=registry)
gpu_utilization_ratio = Gauge("nyx_gpu_utilization_ratio", "NVIDIA GPU utilization ratio.", ["gpu", "name"], registry=registry)
gpu_power_watts = Gauge("nyx_gpu_power_watts", "NVIDIA GPU power draw.", ["gpu", "name"], registry=registry)

app = FastAPI(title="Nyx Observability")
_state_lock = threading.Lock()
_last_ingested = 0.0


def now_dt(ts: Any | None = None) -> datetime:
    if ts is None:
        return datetime.now(timezone.utc)
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)


def db() -> psycopg.Connection:
    return psycopg.connect(DATABASE_URL, autocommit=True)


def init_db() -> None:
    if not SCHEMA_FILE.exists():
        raise FileNotFoundError(SCHEMA_FILE)
    with db() as conn:
        conn.execute(SCHEMA_FILE.read_text())


def init_prometheus_from_db() -> None:
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT event_type, extract(epoch from max(created_at))
                FROM usage_events
                WHERE event_type IN ('discord_message', 'llm_request')
                  AND coalesce(status, 'success') IN ('', 'success', 'completed')
                GROUP BY event_type
                """
            )
            for event_type, ts in cur.fetchall():
                if not ts:
                    continue
                if event_type == "discord_message":
                    last_success_timestamp_seconds.labels(component="discord").set(float(ts))
                elif event_type == "llm_request":
                    last_success_timestamp_seconds.labels(component="llm").set(float(ts))


def safe_label(value: Any, default: str = "unknown") -> str:
    text = str(value or "").strip()
    return text if text else default


def upsert_user(cur: psycopg.Cursor, ev: dict[str, Any]) -> None:
    user_id = str(ev.get("discord_user_id") or "")
    if not user_id:
        return
    cur.execute(
        """
        INSERT INTO discord_users(discord_user_id, username, global_name, display_name, first_seen_at, last_seen_at)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (discord_user_id)
        DO UPDATE SET
            username = EXCLUDED.username,
            global_name = EXCLUDED.global_name,
            display_name = EXCLUDED.display_name,
            last_seen_at = EXCLUDED.last_seen_at
        """,
        (
            user_id,
            str(ev.get("username") or ""),
            str(ev.get("global_name") or ""),
            str(ev.get("display_name") or ""),
            now_dt(ev.get("created_at")),
            now_dt(ev.get("created_at")),
        ),
    )


def upsert_session_identity(cur: psycopg.Cursor, ev: dict[str, Any]) -> None:
    session_id = str(ev.get("session_id") or "")
    user_id = str(ev.get("discord_user_id") or "")
    if not session_id or not user_id:
        return
    cur.execute(
        """
        INSERT INTO session_identities (
            session_id, session_key, discord_user_id, username, global_name, display_name,
            guild_id, channel_id, channel_type, updated_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (session_id)
        DO UPDATE SET
            session_key = EXCLUDED.session_key,
            discord_user_id = EXCLUDED.discord_user_id,
            username = EXCLUDED.username,
            global_name = EXCLUDED.global_name,
            display_name = EXCLUDED.display_name,
            guild_id = EXCLUDED.guild_id,
            channel_id = EXCLUDED.channel_id,
            channel_type = EXCLUDED.channel_type,
            updated_at = EXCLUDED.updated_at
        """,
        (
            session_id,
            str(ev.get("session_key") or ""),
            user_id,
            str(ev.get("username") or ""),
            str(ev.get("global_name") or ""),
            str(ev.get("display_name") or ""),
            str(ev.get("guild_id") or ""),
            str(ev.get("channel_id") or ""),
            str(ev.get("channel_type") or ""),
            now_dt(ev.get("created_at")),
        ),
    )


def enrich_from_session(cur: psycopg.Cursor, ev: dict[str, Any]) -> dict[str, Any]:
    if ev.get("discord_user_id"):
        return ev
    session_id = str(ev.get("session_id") or "")
    if not session_id:
        return ev
    cur.execute(
        """
        SELECT discord_user_id, username, global_name, display_name, guild_id, channel_id, channel_type, session_key
        FROM session_identities
        WHERE session_id = %s
        """,
        (session_id,),
    )
    row = cur.fetchone()
    if not row:
        return ev
    enriched = dict(ev)
    keys = ["discord_user_id", "username", "global_name", "display_name", "guild_id", "channel_id", "channel_type", "session_key"]
    for key, value in zip(keys, row):
        enriched.setdefault(key, value)
        if not enriched.get(key):
            enriched[key] = value
    return enriched


def insert_event(cur: psycopg.Cursor, ev: dict[str, Any]) -> None:
    cur.execute(
        """
        INSERT INTO usage_events (
            event_id, created_at, event_type, discord_user_id, username, global_name, display_name,
            guild_id, channel_id, message_id, session_key, session_id, model, tool_name,
            prompt_tokens, completion_tokens, total_tokens, duration_seconds, tokens_per_second,
            status, component, endpoint, channel_type, raw
        )
        VALUES (
            %(event_id)s, %(created_at)s, %(event_type)s, %(discord_user_id)s, %(username)s, %(global_name)s, %(display_name)s,
            %(guild_id)s, %(channel_id)s, %(message_id)s, %(session_key)s, %(session_id)s, %(model)s, %(tool_name)s,
            %(prompt_tokens)s, %(completion_tokens)s, %(total_tokens)s, %(duration_seconds)s, %(tokens_per_second)s,
            %(status)s, %(component)s, %(endpoint)s, %(channel_type)s, %(raw)s
        )
        ON CONFLICT (event_id) DO NOTHING
        """,
        {
            "event_id": str(ev.get("event_id") or ""),
            "created_at": now_dt(ev.get("created_at")),
            "event_type": str(ev.get("event_type") or ""),
            "discord_user_id": str(ev.get("discord_user_id") or "") or None,
            "username": str(ev.get("username") or ""),
            "global_name": str(ev.get("global_name") or ""),
            "display_name": str(ev.get("display_name") or ""),
            "guild_id": str(ev.get("guild_id") or ""),
            "channel_id": str(ev.get("channel_id") or ""),
            "message_id": str(ev.get("message_id") or ""),
            "session_key": str(ev.get("session_key") or ""),
            "session_id": str(ev.get("session_id") or ""),
            "model": str(ev.get("model") or ""),
            "tool_name": str(ev.get("tool_name") or ""),
            "prompt_tokens": int(ev.get("prompt_tokens") or 0),
            "completion_tokens": int(ev.get("completion_tokens") or 0),
            "total_tokens": int(ev.get("total_tokens") or 0),
            "duration_seconds": float(ev.get("duration_seconds") or 0.0),
            "tokens_per_second": float(ev.get("tokens_per_second") or 0.0),
            "status": str(ev.get("status") or ""),
            "component": str(ev.get("component") or "nyx"),
            "endpoint": str(ev.get("endpoint") or ""),
            "channel_type": str(ev.get("channel_type") or ""),
            "raw": json.dumps(ev, ensure_ascii=False),
        },
    )


def observe_prometheus(ev: dict[str, Any]) -> None:
    global _last_ingested
    typ = ev.get("event_type")
    if typ in {"discord_message", "session_context"}:
        if typ == "session_context":
            with _state_lock:
                _last_ingested = time.time()
            return
        discord_messages_total.labels(channel_type=safe_label(ev.get("channel_type"))).inc()
        last_success_timestamp_seconds.labels(component="discord").set(time.time())
    elif typ == "llm_request":
        model = safe_label(ev.get("model"))
        status = safe_label(ev.get("status"), "success")
        endpoint = safe_label(ev.get("endpoint"), "chat")
        component = safe_label(ev.get("component"), "llm")
        total = int(ev.get("total_tokens") or 0)
        prompt = int(ev.get("prompt_tokens") or 0)
        completion = int(ev.get("completion_tokens") or 0)
        duration = float(ev.get("duration_seconds") or 0.0)
        llm_requests_total.labels(model=model, status=status, component=component, endpoint=endpoint).inc()
        llm_tokens_total.labels(model=model, token_type="prompt").inc(prompt)
        llm_tokens_total.labels(model=model, token_type="completion").inc(completion)
        llm_tokens_total.labels(model=model, token_type="total").inc(total)
        llm_request_duration_seconds.labels(model=model, status=status, endpoint=endpoint).observe(duration)
        if duration > 0 and total > 0:
            llm_tokens_per_second.labels(model=model, endpoint=endpoint).set(total / duration)
        if status == "success":
            last_success_timestamp_seconds.labels(component="llm").set(time.time())
        else:
            errors_total.labels(component="llm", status=status).inc()
    elif typ == "tool_call":
        tool = safe_label(ev.get("tool_name"))
        status = safe_label(ev.get("status"), "success")
        duration = float(ev.get("duration_seconds") or 0.0)
        tool_calls_total.labels(tool_name=tool, status=status, component="tool").inc()
        tool_duration_seconds.labels(tool_name=tool, status=status).observe(duration)
        if status not in {"success", "completed"}:
            errors_total.labels(component="tool", status=status).inc()
    with _state_lock:
        _last_ingested = time.time()


def read_offset() -> int:
    try:
        return int(OFFSET_FILE.read_text().strip() or "0")
    except Exception:
        return 0


def write_offset(offset: int) -> None:
    OFFSET_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = OFFSET_FILE.with_suffix(".tmp")
    tmp.write_text(str(offset))
    tmp.replace(OFFSET_FILE)


def ingest_once() -> int:
    if not EVENT_LOG.exists():
        return 0
    offset = read_offset()
    size = EVENT_LOG.stat().st_size
    if offset > size:
        offset = 0
    count = 0
    with EVENT_LOG.open("rb") as fh:
        fh.seek(offset)
        lines = fh.readlines()
        new_offset = fh.tell()
    if not lines:
        return 0
    with db() as conn:
        with conn.cursor() as cur:
            for raw in lines:
                try:
                    ev = json.loads(raw.decode("utf-8"))
                    if not isinstance(ev, dict):
                        continue
                    upsert_user(cur, ev)
                    if ev.get("event_type") == "session_context":
                        upsert_session_identity(cur, ev)
                    ev = enrich_from_session(cur, ev)
                    insert_event(cur, ev)
                    observe_prometheus(ev)
                    count += 1
                except Exception as exc:
                    errors_total.labels(component="ingest", status=type(exc).__name__).inc()
    write_offset(new_offset)
    return count


def refresh_rollups() -> None:
    with db() as conn:
        conn.execute("SELECT refresh_discord_user_daily_rollups(now() - interval '30 days')")


def collect_gpu() -> None:
    cmd = [
        "nvidia-smi",
        "--query-gpu=index,name,memory.used,memory.total,temperature.gpu,utilization.gpu,power.draw",
        "--format=csv,noheader,nounits",
    ]
    try:
        out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL, timeout=5)
    except Exception:
        return
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 7:
            continue
        idx, name, mem_used, mem_total, temp, util, power = parts[:7]
        labels = {"gpu": idx, "name": name}
        try:
            gpu_memory_used_bytes.labels(**labels).set(float(mem_used) * 1024 * 1024)
            gpu_memory_total_bytes.labels(**labels).set(float(mem_total) * 1024 * 1024)
            gpu_temperature_celsius.labels(**labels).set(float(temp))
            gpu_utilization_ratio.labels(**labels).set(float(util) / 100.0)
            gpu_power_watts.labels(**labels).set(float(power))
        except Exception:
            continue


def background_loop() -> None:
    init_db()
    init_prometheus_from_db()
    last_rollup = 0.0
    while True:
        try:
            ingest_once()
            collect_gpu()
            if time.time() - last_rollup >= ROLLUP_INTERVAL_SECONDS:
                refresh_rollups()
                last_rollup = time.time()
        except Exception as exc:
            errors_total.labels(component="sidecar", status=type(exc).__name__).inc()
        time.sleep(POLL_SECONDS)


@app.on_event("startup")
def startup() -> None:
    thread = threading.Thread(target=background_loop, name="nyx-observability-ingest", daemon=True)
    thread.start()


@app.get("/health")
def health() -> dict[str, Any]:
    with _state_lock:
        last = _last_ingested
    return {"ok": True, "event_log": str(EVENT_LOG), "last_ingested": last}


@app.get("/metrics")
def metrics() -> Response:
    active_requests.labels(component="nyx").set(0)
    queue_depth.labels(component="nyx").set(0)
    collect_gpu()
    return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)
