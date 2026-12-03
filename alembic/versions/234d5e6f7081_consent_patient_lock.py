"""Serialize consent revocation and alert transitions with patient processing."""
from alembic import op

revision = '234d5e6f7081'
down_revision = '123c4d5e6f70'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
    CREATE OR REPLACE FUNCTION public.app_revoke_patient_consent(p_patient uuid, p_at timestamptz)
    RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER
    SET search_path=pg_catalog,public AS $$
    DECLARE v_tenant uuid; v_actor uuid; v_updated integer;
    BEGIN
      v_tenant := public.app_current_tenant();
      v_actor := public.app_current_staff();
      IF v_tenant IS NULL OR v_actor IS NULL
         OR public.app_staff_role() IS DISTINCT FROM 'clinician'
         OR NOT public.app_staff_assigned(p_patient) THEN
        RAISE EXCEPTION 'clinician care-team authorization required' USING ERRCODE='42501';
      END IF;
      PERFORM pg_advisory_xact_lock(('x' || substr(encode(sha256(convert_to('patient:' || v_tenant::text || ':' || p_patient::text, 'UTF8')), 'hex'), 1, 16))::bit(64)::bigint);
      UPDATE public.patients
         SET consent_active=false
       WHERE id=p_patient AND tenant_id=v_tenant AND consent_active=true;
      GET DIAGNOSTICS v_updated = ROW_COUNT;
      IF v_updated > 0 THEN
        INSERT INTO public.audit_events (tenant_id,actor_id,patient_id,action,occurred_at)
        VALUES (v_tenant,v_actor,p_patient,'consent_revoked',p_at);
      END IF;
      RETURN v_updated > 0;
    END $$
    """)
    op.execute("""
    CREATE OR REPLACE FUNCTION public.app_transition_alert(p_alert uuid,p_action text,p_now timestamptz)
    RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
    DECLARE v_tenant uuid; v_staff uuid; v_patient uuid; v_status text;
    BEGIN
      v_tenant:=public.app_current_tenant(); v_staff:=public.app_current_staff();
      IF v_tenant IS NULL OR v_staff IS NULL OR public.app_staff_role() IS DISTINCT FROM 'clinician'
        THEN RAISE EXCEPTION 'clinician required' USING ERRCODE='42501'; END IF;
      IF p_action NOT IN ('acknowledge','resolve') THEN RAISE EXCEPTION 'invalid action' USING ERRCODE='22023'; END IF;
      SELECT a.patient_id INTO v_patient FROM public.alerts a
        WHERE a.id=p_alert AND a.tenant_id=v_tenant;
      IF v_patient IS NULL OR NOT public.app_staff_can_read(v_patient)
        THEN RAISE EXCEPTION 'alert not found' USING ERRCODE='42501'; END IF;
      PERFORM pg_advisory_xact_lock(('x' || substr(encode(sha256(convert_to('patient:' || v_tenant::text || ':' || v_patient::text, 'UTF8')), 'hex'), 1, 16))::bit(64)::bigint);
      -- Recheck consent and authorization after waiting for the patient lock.
      SELECT a.patient_id,a.status INTO v_patient,v_status FROM public.alerts a
        JOIN public.patients p ON p.id=a.patient_id AND p.tenant_id=a.tenant_id
        WHERE a.id=p_alert AND a.tenant_id=v_tenant AND p.consent_active
        FOR UPDATE OF a;
      IF v_patient IS NULL OR NOT public.app_staff_can_read(v_patient)
        THEN RAISE EXCEPTION 'alert not found' USING ERRCODE='42501'; END IF;
      IF p_action='acknowledge' AND v_status='open' THEN
        UPDATE public.alerts SET status='acknowledged',acknowledged_at=p_now,acknowledged_by=v_staff WHERE id=p_alert;
        v_status:='acknowledged';
      ELSIF p_action='resolve' AND v_status='acknowledged' THEN
        UPDATE public.alerts SET status='resolved',resolved_at=p_now,resolved_by=v_staff WHERE id=p_alert;
        v_status:='resolved';
      ELSE
        RAISE EXCEPTION 'invalid alert transition' USING ERRCODE='22023';
      END IF;
      INSERT INTO public.audit_events(tenant_id,actor_id,patient_id,action,occurred_at)
        VALUES(v_tenant,v_staff,v_patient,'alert_'||p_action,p_now);
      RETURN v_status;
    END $$
    """)


def downgrade():
    op.execute("""
    CREATE OR REPLACE FUNCTION public.app_revoke_patient_consent(p_patient uuid, p_at timestamptz)
    RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER
    SET search_path=pg_catalog,public AS $$
    DECLARE v_tenant uuid; v_actor uuid; v_updated integer;
    BEGIN
      v_tenant := public.app_current_tenant();
      v_actor := public.app_current_staff();
      IF v_tenant IS NULL OR v_actor IS NULL
         OR public.app_staff_role() IS DISTINCT FROM 'clinician'
         OR NOT public.app_staff_assigned(p_patient) THEN
        RAISE EXCEPTION 'clinician care-team authorization required' USING ERRCODE='42501';
      END IF;
      UPDATE public.patients
         SET consent_active=false
       WHERE id=p_patient AND tenant_id=v_tenant AND consent_active=true;
      GET DIAGNOSTICS v_updated = ROW_COUNT;
      IF v_updated > 0 THEN
        INSERT INTO public.audit_events (tenant_id,actor_id,patient_id,action,occurred_at)
        VALUES (v_tenant,v_actor,p_patient,'consent_revoked',p_at);
      END IF;
      RETURN v_updated > 0;
    END $$
    """)
    op.execute("""
    CREATE OR REPLACE FUNCTION public.app_transition_alert(p_alert uuid,p_action text,p_now timestamptz)
    RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
    DECLARE v_tenant uuid; v_staff uuid; v_patient uuid; v_status text;
    BEGIN
      v_tenant:=public.app_current_tenant(); v_staff:=public.app_current_staff();
      IF v_tenant IS NULL OR v_staff IS NULL OR public.app_staff_role() IS DISTINCT FROM 'clinician'
        THEN RAISE EXCEPTION 'clinician required' USING ERRCODE='42501'; END IF;
      IF p_action NOT IN ('acknowledge','resolve') THEN RAISE EXCEPTION 'invalid action' USING ERRCODE='22023'; END IF;
      SELECT a.patient_id,a.status INTO v_patient,v_status FROM public.alerts a
        JOIN public.patients p ON p.id=a.patient_id AND p.tenant_id=a.tenant_id
        WHERE a.id=p_alert AND a.tenant_id=v_tenant AND p.consent_active
        FOR UPDATE OF a;
      IF v_patient IS NULL OR NOT public.app_staff_can_read(v_patient)
        THEN RAISE EXCEPTION 'alert not found' USING ERRCODE='42501'; END IF;
      IF p_action='acknowledge' AND v_status='open' THEN
        UPDATE public.alerts SET status='acknowledged',acknowledged_at=p_now,acknowledged_by=v_staff WHERE id=p_alert;
        v_status:='acknowledged';
      ELSIF p_action='resolve' AND v_status='acknowledged' THEN
        UPDATE public.alerts SET status='resolved',resolved_at=p_now,resolved_by=v_staff WHERE id=p_alert;
        v_status:='resolved';
      ELSE
        RAISE EXCEPTION 'invalid alert transition' USING ERRCODE='22023';
      END IF;
      INSERT INTO public.audit_events(tenant_id,actor_id,patient_id,action,occurred_at)
        VALUES(v_tenant,v_staff,v_patient,'alert_'||p_action,p_now);
      RETURN v_status;
    END $$
    """)
