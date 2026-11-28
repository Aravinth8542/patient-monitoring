"""Transaction-bound processor scope from a persisted pending evaluation."""
from alembic import op
revision = '60718293a4b5'
down_revision = '5f60718293a4'
branch_labels = None
depends_on = None
ROLE = 'patient_monitoring_alert_processor'


def upgrade():
    op.execute("""CREATE FUNCTION public.app_processor_scope(p_tenant uuid,p_patient uuid)
      RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,public AS $$
      DECLARE secret bytea; expected text;
      BEGIN
        IF session_user <> 'patient_monitoring_alert_processor' OR p_tenant IS NULL OR p_patient IS NULL THEN RETURN false; END IF;
        SELECT k.secret INTO secret FROM app_private.context_key k WHERE k.id=1;
        expected := encode(public.hmac(convert_to('processor:' || p_tenant::text || ':' || p_patient::text || ':' || pg_backend_pid()::text || ':' || txid_current()::text,'UTF8'),secret,'sha256'),'hex');
        RETURN COALESCE(expected = current_setting('app.processor_signature',true),false)
          AND EXISTS (SELECT 1 FROM public.patients p WHERE p.id=p_patient AND p.tenant_id=p_tenant AND p.consent_active);
      END $$""")
    op.execute("""CREATE FUNCTION public.app_authorize_alert_job(p_job uuid)
      RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
      DECLARE j record; secret bytea; signature text;
      BEGIN
        IF session_user <> 'patient_monitoring_alert_processor' THEN RAISE EXCEPTION 'processor required' USING ERRCODE='42501'; END IF;
        PERFORM set_config('app.processor_signature','',true);
        SELECT q.tenant_id,q.patient_id INTO j FROM public.pending_alert_evaluations q
          JOIN public.patients p ON p.id=q.patient_id AND p.tenant_id=q.tenant_id
          WHERE q.id=p_job AND p.consent_active;
        IF NOT FOUND THEN RETURN false; END IF;
        SELECT k.secret INTO secret FROM app_private.context_key k WHERE k.id=1;
        signature := encode(public.hmac(convert_to('processor:' || j.tenant_id::text || ':' || j.patient_id::text || ':' || pg_backend_pid()::text || ':' || txid_current()::text,'UTF8'),secret,'sha256'),'hex');
        PERFORM set_config('app.processor_signature',signature,true);
        RETURN true;
      END $$""")
    for signature in ('app_processor_scope(uuid,uuid)', 'app_authorize_alert_job(uuid)'):
        op.execute(f'REVOKE ALL ON FUNCTION public.{signature} FROM PUBLIC')
        op.execute(f'GRANT EXECUTE ON FUNCTION public.{signature} TO {ROLE}')
    for policy in ('alert_tenant_staff','alert_device_insert','alert_device_retract'):
        op.execute(f'ALTER POLICY {policy} ON public.alerts TO patient_monitoring_runtime')
    for table in ('patients','observations','alerts'):
        patient = 'id' if table == 'patients' else 'patient_id'
        scope = f'public.app_processor_scope(tenant_id,{patient})'
        op.execute(f'GRANT SELECT ON public.{table} TO {ROLE}')
        op.execute(f'CREATE POLICY processor_read ON public.{table} FOR SELECT TO {ROLE} USING ({scope})')
    op.execute(f'GRANT SELECT ON public.tenants TO {ROLE}')
    op.execute(f"""CREATE POLICY processor_read ON public.tenants FOR SELECT TO {ROLE}
      USING (EXISTS (SELECT 1 FROM public.patients p WHERE p.tenant_id=tenants.id AND public.app_processor_scope(p.tenant_id,p.id)))""")
    op.execute(f'GRANT INSERT ON public.alerts TO {ROLE}')
    op.execute(f'GRANT UPDATE (episode_start,episode_end,qualified_at,last_observation_at,severity,status,is_retrospective,acknowledged_at,acknowledged_by,resolved_at,resolved_by,retracted_at,retraction_reason,superseded_by_id) ON public.alerts TO {ROLE}')
    scope = 'public.app_processor_scope(tenant_id,patient_id)'
    op.execute(f'CREATE POLICY processor_insert ON public.alerts FOR INSERT TO {ROLE} WITH CHECK ({scope})')
    op.execute(f'CREATE POLICY processor_update ON public.alerts FOR UPDATE TO {ROLE} USING ({scope}) WITH CHECK ({scope})')
    op.execute("""CREATE OR REPLACE FUNCTION public.app_record_system_alert_audit(
        p_alert uuid, p_action text, p_now timestamptz, p_changes jsonb
      ) RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
      DECLARE a record; v_id uuid;
      BEGIN
        IF session_user <> 'patient_monitoring_alert_processor' OR p_action IS NULL OR
           p_action NOT IN ('create','update','retract','supersede') OR p_changes IS NULL THEN
          RAISE EXCEPTION 'invalid processor audit request' USING ERRCODE='42501';
        END IF;
        SELECT tenant_id,patient_id,status INTO a FROM public.alerts WHERE id=p_alert AND public.app_processor_scope(tenant_id,patient_id);
        IF NOT FOUND OR (p_action='retract' AND a.status <> 'retracted') OR
           (p_action='supersede' AND a.status <> 'superseded') OR
           (p_action='create' AND a.status <> 'open') THEN
          RAISE EXCEPTION 'invalid alert audit target' USING ERRCODE='42501';
        END IF;
        INSERT INTO public.audit_events(tenant_id,actor_id,patient_id,action,occurred_at,reason)
        VALUES(a.tenant_id,'00000000-0000-0000-0000-000000000000',a.patient_id,
          'alert_system_' || p_action,p_now,
          jsonb_build_object('alert_id',p_alert,'changes',p_changes)::text)
        RETURNING id INTO v_id;
        RETURN v_id;
      END $$""")
    op.execute(f'GRANT EXECUTE ON FUNCTION public.app_record_system_alert_audit(uuid,text,timestamptz,jsonb) TO {ROLE}')


def downgrade():
    raise RuntimeError('Processor scope downgrade requires security review')
