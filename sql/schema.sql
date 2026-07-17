CREATE TABLE IF NOT EXISTS discord_users (
    discord_user_id TEXT PRIMARY KEY,
    username TEXT NOT NULL DEFAULT '',
    global_name TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS usage_events (
    event_id TEXT PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL,
    event_type TEXT NOT NULL,
    discord_user_id TEXT REFERENCES discord_users(discord_user_id),
    username TEXT NOT NULL DEFAULT '',
    global_name TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    guild_id TEXT NOT NULL DEFAULT '',
    channel_id TEXT NOT NULL DEFAULT '',
    message_id TEXT NOT NULL DEFAULT '',
    session_key TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    tool_name TEXT NOT NULL DEFAULT '',
    prompt_tokens BIGINT NOT NULL DEFAULT 0,
    completion_tokens BIGINT NOT NULL DEFAULT 0,
    total_tokens BIGINT NOT NULL DEFAULT 0,
    duration_seconds DOUBLE PRECISION NOT NULL DEFAULT 0,
    tokens_per_second DOUBLE PRECISION NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT '',
    component TEXT NOT NULL DEFAULT 'nyx',
    endpoint TEXT NOT NULL DEFAULT '',
    channel_type TEXT NOT NULL DEFAULT '',
    raw JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS usage_events_created_at_idx ON usage_events(created_at DESC);
CREATE INDEX IF NOT EXISTS usage_events_user_created_idx ON usage_events(discord_user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS usage_events_type_created_idx ON usage_events(event_type, created_at DESC);
CREATE INDEX IF NOT EXISTS usage_events_model_created_idx ON usage_events(model, created_at DESC);
CREATE INDEX IF NOT EXISTS usage_events_tool_created_idx ON usage_events(tool_name, created_at DESC);

CREATE TABLE IF NOT EXISTS session_identities (
    session_id TEXT PRIMARY KEY,
    session_key TEXT NOT NULL DEFAULT '',
    discord_user_id TEXT NOT NULL REFERENCES discord_users(discord_user_id),
    username TEXT NOT NULL DEFAULT '',
    global_name TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    guild_id TEXT NOT NULL DEFAULT '',
    channel_id TEXT NOT NULL DEFAULT '',
    channel_type TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS session_identities_user_idx ON session_identities(discord_user_id);

CREATE TABLE IF NOT EXISTS discord_user_daily_rollups (
    day DATE NOT NULL,
    discord_user_id TEXT NOT NULL REFERENCES discord_users(discord_user_id),
    username TEXT NOT NULL DEFAULT '',
    global_name TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    guild_id TEXT NOT NULL DEFAULT '',
    messages BIGINT NOT NULL DEFAULT 0,
    llm_requests BIGINT NOT NULL DEFAULT 0,
    tool_calls BIGINT NOT NULL DEFAULT 0,
    prompt_tokens BIGINT NOT NULL DEFAULT 0,
    completion_tokens BIGINT NOT NULL DEFAULT 0,
    total_tokens BIGINT NOT NULL DEFAULT 0,
    llm_duration_seconds DOUBLE PRECISION NOT NULL DEFAULT 0,
    tool_duration_seconds DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (day, discord_user_id, guild_id)
);

CREATE OR REPLACE FUNCTION refresh_discord_user_daily_rollups(p_since TIMESTAMPTZ DEFAULT now() - interval '14 days')
RETURNS void
LANGUAGE plpgsql
AS $$
BEGIN
    INSERT INTO discord_user_daily_rollups (
        day, discord_user_id, username, global_name, display_name, guild_id,
        messages, llm_requests, tool_calls,
        prompt_tokens, completion_tokens, total_tokens,
        llm_duration_seconds, tool_duration_seconds, updated_at
    )
    SELECT
        date_trunc('day', e.created_at)::date AS day,
        e.discord_user_id,
        max(NULLIF(e.username, '')) AS username,
        max(NULLIF(e.global_name, '')) AS global_name,
        max(NULLIF(e.display_name, '')) AS display_name,
        e.guild_id,
        count(*) FILTER (WHERE e.event_type = 'discord_message') AS messages,
        count(*) FILTER (WHERE e.event_type = 'llm_request') AS llm_requests,
        count(*) FILTER (WHERE e.event_type = 'tool_call') AS tool_calls,
        coalesce(sum(e.prompt_tokens), 0) AS prompt_tokens,
        coalesce(sum(e.completion_tokens), 0) AS completion_tokens,
        coalesce(sum(e.total_tokens), 0) AS total_tokens,
        coalesce(sum(e.duration_seconds) FILTER (WHERE e.event_type = 'llm_request'), 0) AS llm_duration_seconds,
        coalesce(sum(e.duration_seconds) FILTER (WHERE e.event_type = 'tool_call'), 0) AS tool_duration_seconds,
        now()
    FROM usage_events e
    WHERE e.created_at >= p_since
      AND coalesce(e.discord_user_id, '') <> ''
    GROUP BY day, e.discord_user_id, e.guild_id
    ON CONFLICT (day, discord_user_id, guild_id)
    DO UPDATE SET
        username = coalesce(EXCLUDED.username, discord_user_daily_rollups.username),
        global_name = coalesce(EXCLUDED.global_name, discord_user_daily_rollups.global_name),
        display_name = coalesce(EXCLUDED.display_name, discord_user_daily_rollups.display_name),
        messages = EXCLUDED.messages,
        llm_requests = EXCLUDED.llm_requests,
        tool_calls = EXCLUDED.tool_calls,
        prompt_tokens = EXCLUDED.prompt_tokens,
        completion_tokens = EXCLUDED.completion_tokens,
        total_tokens = EXCLUDED.total_tokens,
        llm_duration_seconds = EXCLUDED.llm_duration_seconds,
        tool_duration_seconds = EXCLUDED.tool_duration_seconds,
        updated_at = now();
END;
$$;
