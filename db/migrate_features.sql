-- Idempotent migration applying all implementation-plan features (Steps 1, 3, 5, 5B, 6)
-- to an existing SIR PostgreSQL database.

-- Step 1: One open verification request per voter
CREATE UNIQUE INDEX IF NOT EXISTS uq_one_open_verification_per_voter
    ON verification_request(epic)
    WHERE status = 'OPEN';

-- Step 3: Decision trace columns & adjustable rule settings
ALTER TABLE verification_request
    ADD COLUMN IF NOT EXISTS decision_trace jsonb,
    ADD COLUMN IF NOT EXISTS decided_by text;

CREATE TABLE IF NOT EXISTS rule_settings (
    id                        integer PRIMARY KEY CHECK (id = 1),
    name_similarity_threshold numeric(4,3) NOT NULL DEFAULT 0.650 CHECK (name_similarity_threshold BETWEEN 0 AND 1),
    age_tolerance             integer NOT NULL DEFAULT 2 CHECK (age_tolerance BETWEEN 0 AND 20),
    updated_by                text,
    updated_at                timestamptz NOT NULL DEFAULT now()
);

INSERT INTO rule_settings(id, name_similarity_threshold, age_tolerance, updated_by)
VALUES (1, 0.650, 2, 'system')
ON CONFLICT (id) DO NOTHING;

-- Step 5: Duplicate review table
CREATE TABLE IF NOT EXISTS duplicate_review (
    review_id  bigserial PRIMARY KEY,
    epic_a     text NOT NULL REFERENCES voter(epic),
    epic_b     text NOT NULL REFERENCES voter(epic),
    score      numeric(5,4) NOT NULL,
    status     text NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'KEEP', 'DUPLICATE')),
    decided_by text,
    decided_at timestamptz,
    CHECK (epic_a < epic_b),
    UNIQUE (epic_a, epic_b)
);

-- Step 5B: Unusual household review table
CREATE TABLE IF NOT EXISTS household_review (
    review_id     bigserial PRIMARY KEY,
    part_no       integer NOT NULL,
    section_no    integer NOT NULL,
    house_no      text NOT NULL,
    anomaly_score numeric(6,4) NOT NULL,
    status        text NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'NOTED')),
    note          text,
    decided_by    text,
    decided_at    timestamptz,
    UNIQUE (part_no, section_no, house_no)
);

-- Step 6: SHA-256 hash chain columns on audit_log
ALTER TABLE audit_log
    ADD COLUMN IF NOT EXISTS prev_hash text NOT NULL DEFAULT 'GENESIS',
    ADD COLUMN IF NOT EXISTS row_hash  text NOT NULL DEFAULT '';

CREATE OR REPLACE FUNCTION audit_voter_status() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_prev_hash  text;
    v_changed_at timestamptz := clock_timestamp();
    v_changed_by text := current_user;
    v_iso        text;
    v_row_hash   text;
BEGIN
    IF OLD.status IS DISTINCT FROM NEW.status THEN
        SELECT row_hash INTO v_prev_hash
        FROM audit_log
        ORDER BY audit_id DESC
        LIMIT 1;

        IF v_prev_hash IS NULL OR v_prev_hash = '' THEN
            v_prev_hash := 'GENESIS';
        END IF;

        v_iso := to_char(v_changed_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"');
        v_row_hash := encode(
            sha256(
                convert_to(
                    concat_ws(
                        '|',
                        v_prev_hash,
                        'voter',
                        NEW.epic,
                        coalesce(OLD.status::text, ''),
                        coalesce(NEW.status::text, ''),
                        v_iso,
                        v_changed_by
                    ),
                    'UTF8'
                )
            ),
            'hex'
        );

        INSERT INTO audit_log(
            table_name, record_key, old_value, new_value,
            changed_at, changed_by, prev_hash, row_hash
        )
        VALUES (
            'voter', NEW.epic, OLD.status::text, NEW.status::text,
            v_changed_at, v_changed_by, v_prev_hash, v_row_hash
        );
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION fn_send_verification_request(p_form bigint) RETURNS bigint
LANGUAGE plpgsql AS $$
DECLARE
    v   voter%ROWTYPE;
    req bigint;
BEGIN
    SELECT * INTO STRICT v
    FROM voter
    WHERE epic = (SELECT epic FROM enumeration_form WHERE form_id = p_form);

    IF NOT EXISTS (SELECT 1 FROM enumeration_form WHERE form_id = p_form AND status = 'VALID') THEN
        RAISE EXCEPTION 'Enumeration form % must be VALID before field verification', p_form;
    END IF;

    IF v.assigned_blo_id IS NULL THEN
        RAISE EXCEPTION 'No BLO is assigned to voter %; administrator must allocate a BLO first', v.epic;
    END IF;

    IF EXISTS (
        SELECT 1 FROM verification_request
        WHERE epic = v.epic AND status = 'OPEN' AND form_id <> p_form
    ) THEN
        RAISE EXCEPTION 'Voter % already has an open verification request awaiting review', v.epic;
    END IF;

    INSERT INTO verification_request(form_id, epic, blo_id)
    VALUES (p_form, v.epic, v.assigned_blo_id)
    ON CONFLICT (form_id) DO UPDATE SET form_id = EXCLUDED.form_id
    RETURNING request_id INTO req;

    RETURN req;
END;
$$;

CREATE OR REPLACE FUNCTION fn_record_verification(p_request bigint, p_ok boolean, p_report text) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    r verification_request%ROWTYPE;
    f enumeration_form%ROWTYPE;
BEGIN
    IF length(trim(coalesce(p_report, ''))) = 0 THEN
        RAISE EXCEPTION 'Field verification report is required';
    END IF;

    SELECT * INTO STRICT r
    FROM verification_request
    WHERE request_id = p_request
    FOR UPDATE;

    IF r.status <> 'OPEN' THEN
        RAISE EXCEPTION 'Verification request % is already %', p_request, r.status;
    END IF;

    SELECT * INTO STRICT f
    FROM enumeration_form
    WHERE form_id = r.form_id;

    UPDATE verification_request
    SET status       = CASE WHEN p_ok THEN 'VERIFIED' ELSE 'REJECTED' END,
        field_report = trim(p_report),
        completed_at = now()
    WHERE request_id = p_request;

    IF p_ok THEN
        UPDATE voter
        SET name          = COALESCE(NULLIF(trim(f.payload->>'name'), ''), name),
            age           = COALESCE(NULLIF(trim(f.payload->>'age'), '')::integer, age),
            house_no      = COALESCE(NULLIF(trim(f.payload->>'house_no'), ''), house_no),
            status        = 'VERIFIED',
            acceptability = 'ACCEPTABLE'
        WHERE epic = r.epic;
    ELSE
        -- Safety rule: rejecting a request leaves the voter's roll record unchanged.
        INSERT INTO voter_notification(epic, request_id, title, message)
        VALUES (
            r.epic,
            p_request,
            'Request Rejected — Roll Record Unchanged',
            format('Your verification request #%s was rejected. Your existing electoral roll record remains unchanged. Reason: %s', p_request, trim(p_report))
        );
    END IF;
END;
$$;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'voter_role') THEN
        GRANT SELECT ON rule_settings TO voter_role;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'blo_role') THEN
        GRANT SELECT ON rule_settings, duplicate_review, household_review, audit_log TO blo_role;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'admin_role') THEN
        GRANT ALL ON ALL TABLES IN SCHEMA public TO admin_role;
        GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO admin_role;
    END IF;
END $$;
