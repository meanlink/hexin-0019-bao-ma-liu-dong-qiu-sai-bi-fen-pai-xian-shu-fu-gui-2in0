-- 自适应序贯诊断：不再要求赛前扫完全部六种图案，
-- 而是边扫边用参考样本更新故障后验，按信息增益推荐下一图案。

CREATE TABLE adaptive_session (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    board_code text NOT NULL REFERENCES display_board(code),
    harness_revision integer NOT NULL CHECK (harness_revision > 0),
    meter_code text NOT NULL REFERENCES field_meter(code),
    operator_name text NOT NULL,
    -- collecting 仍可补读数；decided 已给诊断建议；handed_off 扫完仍分不清转人工；closed 结束
    status text NOT NULL DEFAULT 'collecting'
        CHECK (status IN ('collecting','decided','handed_off','closed')),
    reading_revision integer NOT NULL DEFAULT 0 CHECK (reading_revision >= 0),
    decided_label text CHECK (decided_label IS NULL OR decided_label IN ('normal','contact_drift','mapping_shift')),
    reference_sha256 text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz,
    CHECK (
      (status = 'decided') = (decided_label IS NOT NULL)
    )
);

-- 会话内每个图案保留当前（可能被补正）的读数；补正走 UPSERT 并提升 reading_revision。
CREATE TABLE adaptive_reading (
    session_id bigint NOT NULL REFERENCES adaptive_session(id) ON DELETE CASCADE,
    pattern_name text NOT NULL REFERENCES lamp_pattern(name),
    first_mask smallint NOT NULL CHECK (first_mask BETWEEN 0 AND 16383),
    second_mask smallint NOT NULL CHECK (second_mask BETWEEN 0 AND 16383),
    settle_ms smallint NOT NULL CHECK (settle_ms BETWEEN 0 AND 2000),
    current_ma smallint NOT NULL CHECK (current_ma BETWEEN 0 AND 2000),
    corrected_count integer NOT NULL DEFAULT 0 CHECK (corrected_count >= 0),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (session_id, pattern_name)
);

-- 同一版读数只允许一个决定；补正提升 reading_revision 后才会产生新决定。
-- 重试同版请求命中该唯一约束，直接返回既有决定，不重新选择、不改原答复。
CREATE TABLE adaptive_decision (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id bigint NOT NULL REFERENCES adaptive_session(id) ON DELETE CASCADE,
    reading_revision integer NOT NULL CHECK (reading_revision >= 0),
    kind text NOT NULL CHECK (kind IN ('next_pattern','diagnose','hand_off')),
    next_pattern text REFERENCES lamp_pattern(name),
    label text CHECK (label IS NULL OR label IN ('normal','contact_drift','mapping_shift')),
    posterior jsonb NOT NULL,
    expected_gain jsonb NOT NULL,
    readings_snapshot jsonb NOT NULL,
    rationale text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (
      (kind = 'next_pattern') = (next_pattern IS NOT NULL)
    ),
    CHECK (
      (kind = 'diagnose') = (label IS NOT NULL)
    ),
    UNIQUE (session_id, reading_revision)
);

CREATE INDEX adaptive_decision_session ON adaptive_decision(session_id, id);
