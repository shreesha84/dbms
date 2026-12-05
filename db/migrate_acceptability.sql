-- Idempotent migration to add voter.acceptability, blo.ai_mode,
-- voter_notification, updated fn_record_verification(), and updated view/grants
-- to an existing SIR PostgreSQL database.

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'acceptability_status') THEN
        CREATE TYPE acceptability_status AS ENUM ('UNREVIEWED', 'ACCEPTABLE', 'UNACCEPTABLE');
    END IF;
END $$;

ALTER TABLE blo
    ADD COLUMN IF NOT EXISTS ai_mode boolean NOT NULL DEFAULT false;

ALTER TABLE voter
    ADD COLUMN IF NOT EXISTS acceptability acceptability_status NOT NULL DEFAULT 'UNREVIEWED';

CREATE INDEX IF NOT EXISTS idx_voter_acceptability ON voter(acceptability);

CREATE TABLE IF NOT EXISTS voter_notification (
    notification_id bigserial PRIMARY KEY,
    epic            text NOT NULL REFERENCES voter(epic),
    request_id      bigint REFERENCES verification_request(request_id),
    title           text NOT NULL CHECK (length(trim(title)) > 0),
    message         text NOT NULL CHECK (length(trim(message)) > 0),
    is_read         boolean NOT NULL DEFAULT false,
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_voter_notification_epic
    ON voter_notification(epic, created_at DESC);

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
        UPDATE voter
        SET status        = 'REJECTED',
            acceptability = 'UNACCEPTABLE'
        WHERE epic = r.epic;

        INSERT INTO voter_notification(epic, request_id, title, message)
        VALUES (
            r.epic,
            p_request,
            'Verification Rejected',
            format('Your verification request #%s was rejected. Reason: %s', p_request, trim(p_report))
        );
    END IF;
END;
$$;

CREATE OR REPLACE VIEW v_blo_assigned_voters AS
SELECT
    b.blo_id,
    b.full_name AS blo_name,
    p.part_no,
    p.assembly_constituency,
    p.name      AS booth_name,
    s.section_no,
    s.section_name,
    v.epic,
    v.serial_no,
    v.name,
    v.house_no,
    v.age,
    v.gender,
    v.status,
    v.acceptability
FROM voter v
JOIN blo b     ON b.blo_id = v.assigned_blo_id
JOIN part p    ON p.part_no = v.part_no
JOIN section s ON s.part_no = v.part_no AND s.section_no = v.section_no;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'voter_role') THEN
        GRANT SELECT, UPDATE ON voter_notification TO voter_role;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'blo_role') THEN
        GRANT SELECT ON blo, voter_notification TO blo_role;
        GRANT UPDATE ON blo TO blo_role;
        GRANT INSERT ON voter_notification TO blo_role;
        GRANT USAGE, SELECT ON SEQUENCE voter_notification_notification_id_seq TO blo_role;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'admin_role') THEN
        GRANT ALL ON ALL TABLES IN SCHEMA public TO admin_role;
        GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO admin_role;
    END IF;
END $$;
