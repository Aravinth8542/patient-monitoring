"""Retain a protected audit chain head and distinguish FHIR exports."""
from alembic import op
revision = 'd7e8f901a2b3'
down_revision = 'c6d7e8f901a2'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("LOCK TABLE public.audit_events IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""CREATE TABLE app_private.audit_chain_heads (
        tenant_id uuid PRIMARY KEY REFERENCES public.tenants(id) ON DELETE CASCADE,
        event_hash text NOT NULL
    )""")
    op.execute("REVOKE ALL ON app_private.audit_chain_heads FROM PUBLIC, patient_monitoring_runtime, patient_monitoring_alert_processor")
    op.execute("""INSERT INTO app_private.audit_chain_heads(tenant_id,event_hash)
        SELECT DISTINCT ON (tenant_id) tenant_id,event_hash FROM public.audit_events
        ORDER BY tenant_id,chain_sequence DESC""")
    op.execute("""CREATE FUNCTION public.app_audit_head_update() RETURNS trigger
      LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
      BEGIN
        INSERT INTO app_private.audit_chain_heads(tenant_id,event_hash)
        VALUES (NEW.tenant_id,NEW.event_hash)
        ON CONFLICT (tenant_id) DO UPDATE SET event_hash=EXCLUDED.event_hash;
        RETURN NEW;
      END $$""")
    op.execute("REVOKE ALL ON FUNCTION public.app_audit_head_update() FROM PUBLIC")
    op.execute("CREATE TRIGGER audit_head_update AFTER INSERT ON public.audit_events FOR EACH ROW EXECUTE FUNCTION public.app_audit_head_update()")
    op.execute("""CREATE OR REPLACE FUNCTION public.app_verify_audit_chain() RETURNS boolean
      LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
      DECLARE tenant uuid; staff uuid; role_name text; r record;
              prior text := repeat('0',64); secret bytea; payload text; digest text;
      BEGIN
        tenant := public.app_current_tenant(); staff := public.app_current_staff();
        IF tenant IS NULL OR staff IS NULL THEN RAISE EXCEPTION 'not authorized'; END IF;
        SELECT s.role INTO role_name FROM public.staff_users s
          WHERE s.id=staff AND s.tenant_id=tenant;
        IF role_name IS DISTINCT FROM 'auditor' THEN RAISE EXCEPTION 'auditor required'; END IF;
        PERFORM pg_advisory_xact_lock(hashtextextended(tenant::text, 77291));
        SELECT k.secret INTO secret FROM app_private.context_key k WHERE k.id=1;
        FOR r IN SELECT * FROM public.audit_events a WHERE a.tenant_id=tenant
          ORDER BY a.chain_sequence LOOP
          payload := concat_ws('|',prior,r.id::text,r.tenant_id::text,r.actor_id::text,
            COALESCE(r.patient_id::text,''),r.action,
            to_char(r.occurred_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US'),
            COALESCE(r.reason,''));
          digest := encode(public.hmac(convert_to(payload,'UTF8'),secret,'sha256'),'hex');
          IF r.previous_hash IS DISTINCT FROM prior OR r.event_hash IS DISTINCT FROM digest
            THEN RETURN false; END IF;
          prior := r.event_hash;
        END LOOP;
        RETURN prior = COALESCE((SELECT h.event_hash FROM app_private.audit_chain_heads h WHERE h.tenant_id=tenant), repeat('0',64));
      END $$""")
    op.execute(f"""
    CREATE OR REPLACE FUNCTION public.app_record_staff_audit(
        p_patient uuid, p_action text, p_occurred_at timestamptz,
        p_reason text DEFAULT NULL
    ) RETURNS uuid
    LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
    DECLARE v_tenant uuid; v_actor uuid; v_id uuid;
    BEGIN
        v_tenant := public.app_current_tenant();
        v_actor := public.app_current_staff();

        IF v_tenant IS NULL OR v_actor IS NULL THEN
            RAISE EXCEPTION 'authenticated staff context required';
        END IF;

        IF p_action IS NULL OR p_action NOT IN ('patient_metadata_read', 'patient_aggregates_read', 'patient_alerts_read', 'patient_fhir_export', 'audit_events_read', 'audit_chain_verified') THEN
            RAISE EXCEPTION 'unsupported audit action';
        END IF;

        IF p_action IN ('patient_metadata_read', 'patient_aggregates_read', 'patient_alerts_read', 'patient_fhir_export') THEN
            IF p_patient IS NULL OR NOT public.app_staff_assigned(p_patient) THEN
                RAISE EXCEPTION 'patient assignment required';
            END IF;
        ELSE
            IF p_patient IS NOT NULL OR public.app_staff_role() IS DISTINCT FROM 'auditor' THEN
                RAISE EXCEPTION 'auditor required';
            END IF;
        END IF;

        INSERT INTO public.audit_events
          (tenant_id,actor_id,patient_id,action,occurred_at,reason)
        VALUES (v_tenant,v_actor,p_patient,p_action,p_occurred_at,p_reason)
        RETURNING id INTO v_id;

        RETURN v_id;
    END $$
    """)


def downgrade():
    raise RuntimeError('Audit integrity downgrade requires reviewed retention plan')
