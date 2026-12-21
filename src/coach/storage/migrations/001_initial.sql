-- 001_initial.sql: Początkowy schemat PostgreSQL dla Coach Gemini AI

CREATE TABLE IF NOT EXISTS schema_migrations (
    version          INTEGER PRIMARY KEY,
    name             TEXT NOT NULL,
    checksum_sha256  TEXT NOT NULL,
    applied_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS oauth_tokens (
    provider              TEXT PRIMARY KEY,
    encrypted_payload     BYTEA NOT NULL,
    token_fingerprint     TEXT NOT NULL,
    bootstrap_source_hash TEXT,
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS daily_metrics (
    metric_date          DATE PRIMARY KEY,
    data_source          TEXT NOT NULL DEFAULT 'garmin_api',
    hrv_last_night_ms    DOUBLE PRECISION,
    hrv_weekly_avg_ms    DOUBLE PRECISION,
    hrv_baseline_low_ms  DOUBLE PRECISION,
    hrv_baseline_high_ms DOUBLE PRECISION,
    hrv_status           TEXT,
    rhr_bpm              INTEGER,
    rhr_7d_avg_bpm       INTEGER,
    sleep_score          INTEGER,
    sleep_total_sec      INTEGER,
    sleep_deep_sec       INTEGER,
    sleep_rem_sec        INTEGER,
    sleep_light_sec      INTEGER,
    sleep_avg_stress     DOUBLE PRECISION,
    bb_morning           INTEGER,
    bb_evening           INTEGER,
    bb_drain             INTEGER,
    steps                INTEGER,
    active_kcal          INTEGER,
    avg_stress           INTEGER,
    max_stress           INTEGER,
    synced_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS activities (
    garmin_activity_id   BIGINT PRIMARY KEY,
    activity_date        DATE NOT NULL,
    start_time_local     TIMESTAMP,
    sport_type           TEXT NOT NULL,
    garmin_type_key      TEXT NOT NULL,
    name                 TEXT NOT NULL,
    distance_m           DOUBLE PRECISION NOT NULL DEFAULT 0,
    duration_sec         DOUBLE PRECISION NOT NULL DEFAULT 0,
    avg_speed_mps        DOUBLE PRECISION,
    gap_speed_mps        DOUBLE PRECISION,
    avg_hr               INTEGER,
    max_hr               INTEGER,
    avg_cadence          DOUBLE PRECISION,
    max_cadence          DOUBLE PRECISION,
    avg_stride_len_m     DOUBLE PRECISION,
    avg_gct_ms           DOUBLE PRECISION,
    avg_vo_cm            DOUBLE PRECISION,
    avg_vr_pct           DOUBLE PRECISION,
    avg_power_w          INTEGER,
    elevation_gain_m     DOUBLE PRECISION,
    elevation_loss_m     DOUBLE PRECISION,
    aerobic_te           DOUBLE PRECISION,
    anaerobic_te         DOUBLE PRECISION,
    te_label             TEXT,
    training_load        DOUBLE PRECISION,
    vo2max               DOUBLE PRECISION,
    avg_swolf            INTEGER,
    pool_length_m        DOUBLE PRECISION,
    weather_temp_c       DOUBLE PRECISION,
    weather_feels_like_c DOUBLE PRECISION,
    weather_wind_kmh     DOUBLE PRECISION,
    weather_humidity_pct INTEGER,
    weather_condition    TEXT,
    synced_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_activities_date ON activities (activity_date DESC);

CREATE TABLE IF NOT EXISTS activity_laps (
    garmin_activity_id   BIGINT NOT NULL REFERENCES activities (garmin_activity_id) ON DELETE CASCADE,
    lap_index            INTEGER NOT NULL,
    lap_kind             TEXT NOT NULL DEFAULT 'work',
    distance_m           DOUBLE PRECISION NOT NULL DEFAULT 0,
    duration_sec         DOUBLE PRECISION NOT NULL DEFAULT 0,
    avg_speed_mps        DOUBLE PRECISION,
    gap_speed_mps        DOUBLE PRECISION,
    avg_hr               INTEGER,
    max_hr               INTEGER,
    avg_cadence          DOUBLE PRECISION,
    stride_len_m         DOUBLE PRECISION,
    gct_ms               DOUBLE PRECISION,
    vo_cm                DOUBLE PRECISION,
    vr_pct               DOUBLE PRECISION,
    avg_power_w          INTEGER,
    elev_gain_m          DOUBLE PRECISION,
    elev_loss_m          DOUBLE PRECISION,
    PRIMARY KEY (garmin_activity_id, lap_index)
);

CREATE TABLE IF NOT EXISTS telegram_messages (
    message_id           BIGINT PRIMARY KEY,
    update_id            BIGINT NOT NULL UNIQUE,
    message_date         DATE NOT NULL,
    sent_at              TIMESTAMPTZ NOT NULL,
    message_kind         TEXT NOT NULL,
    raw_text             TEXT NOT NULL,
    ingested_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_telegram_messages_date ON telegram_messages (message_date DESC);

CREATE TABLE IF NOT EXISTS strength_sessions (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_date         DATE NOT NULL,
    routine_key          TEXT NOT NULL,
    muscle_groups        TEXT NOT NULL,
    source               TEXT NOT NULL DEFAULT 'telegram_hevy',
    source_message_id    BIGINT NOT NULL DEFAULT 0,
    total_tonnage_kg     DOUBLE PRECISION NOT NULL DEFAULT 0,
    total_sets           INTEGER NOT NULL DEFAULT 0,
    raw_text             TEXT,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (session_date, routine_key, source_message_id)
);

CREATE TABLE IF NOT EXISTS strength_sets (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id           BIGINT NOT NULL REFERENCES strength_sessions (id) ON DELETE CASCADE,
    exercise_name        TEXT NOT NULL,
    canonical_name       TEXT,
    set_number           INTEGER NOT NULL,
    weight_kg            DOUBLE PRECISION,
    is_bodyweight        BOOLEAN NOT NULL DEFAULT FALSE,
    reps                 INTEGER,
    duration_sec         INTEGER,
    UNIQUE (session_id, exercise_name, set_number)
);

CREATE INDEX IF NOT EXISTS idx_strength_sets_canonical ON strength_sets (canonical_name, session_id DESC);

CREATE TABLE IF NOT EXISTS mesocycles (
    id                   TEXT PRIMARY KEY,
    start_date           DATE NOT NULL,
    end_date             DATE NOT NULL,
    goal_summary         TEXT NOT NULL,
    phase_sequence       JSONB NOT NULL,
    status               TEXT NOT NULL DEFAULT 'active',
    model_name           TEXT NOT NULL,
    rationale            TEXT NOT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS planned_days (
    id                       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    mesocycle_id             TEXT NOT NULL REFERENCES mesocycles (id) ON DELETE CASCADE,
    workout_date             DATE NOT NULL UNIQUE,
    week_number              INTEGER NOT NULL CHECK (week_number BETWEEN 1 AND 4),
    week_phase               TEXT NOT NULL,
    baseline_type            TEXT NOT NULL,
    baseline_title           TEXT NOT NULL,
    baseline_target          TEXT NOT NULL,
    baseline_distance_km     DOUBLE PRECISION NOT NULL DEFAULT 0,
    baseline_intensity_zone  TEXT,
    baseline_payload         JSONB NOT NULL,
    effective_type           TEXT NOT NULL,
    effective_title          TEXT NOT NULL,
    effective_target         TEXT NOT NULL,
    effective_distance_km    DOUBLE PRECISION NOT NULL DEFAULT 0,
    effective_intensity_zone TEXT,
    effective_payload        JSONB NOT NULL,
    is_modified              BOOLEAN NOT NULL DEFAULT FALSE,
    latest_reason            TEXT,
    effective_hash           TEXT NOT NULL,
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS plan_revisions (
    id                     BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    planned_day_id         BIGINT NOT NULL REFERENCES planned_days (id) ON DELETE CASCADE,
    workout_date           DATE NOT NULL,
    revision_no            INTEGER NOT NULL,
    source                 TEXT NOT NULL,
    original_snapshot      JSONB NOT NULL,
    modified_snapshot      JSONB NOT NULL,
    diff_summary           TEXT NOT NULL,
    reason                 TEXT,
    content_hash           TEXT NOT NULL,
    detected_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (planned_day_id, content_hash)
);

CREATE TABLE IF NOT EXISTS daily_audits (
    audit_date           DATE PRIMARY KEY,
    mesocycle_id         TEXT REFERENCES mesocycles (id) ON DELETE SET NULL,
    input_fingerprint    TEXT NOT NULL,
    model_name           TEXT NOT NULL,
    prompt_tokens        INTEGER,
    output_tokens        INTEGER,
    adherence_status     TEXT NOT NULL,
    override_justified   BOOLEAN,
    readiness_decision   TEXT NOT NULL,
    tomorrow_directive   TEXT NOT NULL,
    user_note            TEXT,
    audit_payload        JSONB NOT NULL,
    telegram_sent_at     TIMESTAMPTZ,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS legacy_reports (
    report_date          DATE PRIMARY KEY,
    source_path          TEXT NOT NULL,
    day_type             TEXT,
    run_distance_km      DOUBLE PRECISION,
    run_sessions         INTEGER,
    had_strength         BOOLEAN NOT NULL DEFAULT FALSE,
    swim_distance_m      INTEGER,
    coach_decision       TEXT,
    parse_status         TEXT NOT NULL,
    parse_warnings       JSONB NOT NULL DEFAULT '[]'::jsonb,
    raw_markdown         TEXT NOT NULL,
    imported_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS sync_state (
    key                  TEXT PRIMARY KEY,
    value                JSONB NOT NULL,
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
