"""Restricted queue interface for the alert processor."""
from alembic import op
revision = '718293a4b5c6'
down_revision = '60718293a4b5'
branch_labels = None
depends_on = None


def upgrade():
    op.execute('''CREATE FUNCTION public.app_queue_alert_job(p_device uuid,p_ids uuid[],p_now timestamptz)
    RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
    DECLARE d record; j uuid := gen_random_uuid();
    BEGIN
      SELECT tenant_id,patient_id INTO d FROM public.devices WHERE id=p_device;
      IF session_user NOT IN ('patient_monitoring_runtime',current_user) OR NOT FOUND
        OR public.app_current_tenant() IS DISTINCT FROM d.tenant_id OR public.app_current_staff() IS NOT NULL
        OR COALESCE(cardinality(p_ids),0)=0 OR NOT EXISTS (SELECT 1 FROM public.patients p WHERE p.id=d.patient_id AND p.tenant_id=d.tenant_id AND p.consent_active)
        OR EXISTS (SELECT 1 FROM unnest(p_ids) AS x(id) WHERE NOT EXISTS (SELECT 1 FROM public.observations o WHERE o.id=x.id AND o.device_id=p_device AND o.tenant_id=d.tenant_id AND o.patient_id=d.patient_id))
      THEN RAISE EXCEPTION 'invalid queue context' USING ERRCODE='42501'; END IF;
      INSERT INTO public.pending_alert_evaluations(id,tenant_id,patient_id,observation_ids,evaluation_now) VALUES(j,d.tenant_id,d.patient_id,p_ids,p_now);
      RETURN j;
    END $$''')
    op.execute('''CREATE FUNCTION public.app_due_alert_jobs(p_now timestamptz,p_limit integer)
    RETURNS TABLE(id uuid,tenant_id uuid,patient_id uuid) LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
      SELECT q.id,q.tenant_id,q.patient_id FROM public.pending_alert_evaluations q
      JOIN public.patients p ON p.id=q.patient_id AND p.tenant_id=q.tenant_id
      WHERE session_user='patient_monitoring_alert_processor' AND p.consent_active AND EXISTS
        (SELECT 1 FROM public.observations o WHERE o.id=ANY(q.observation_ids) AND o.tenant_id=q.tenant_id AND o.patient_id=q.patient_id AND o.effective_at<=p_now)
      ORDER BY q.created_at,q.id LIMIT greatest(0,least(p_limit,1000)) $$''')
    for signature, role in [('app_queue_alert_job(uuid,uuid[],timestamptz)','patient_monitoring_runtime'),('app_due_alert_jobs(timestamptz,integer)','patient_monitoring_alert_processor')]:
        op.execute(f'REVOKE ALL ON FUNCTION public.{signature} FROM PUBLIC')
        op.execute(f'GRANT EXECUTE ON FUNCTION public.{signature} TO {role}')
    role='patient_monitoring_alert_processor'
    op.execute(f'GRANT SELECT, DELETE, UPDATE (observation_ids) ON public.pending_alert_evaluations TO {role}')
    for action in ('SELECT','DELETE','UPDATE'):
        op.execute(f'CREATE POLICY processor_queue_{action.lower()} ON public.pending_alert_evaluations FOR {action} TO {role} USING (public.app_processor_scope(tenant_id,patient_id))')


def downgrade():
    for action in ('select','delete','update'):
        op.execute(f'DROP POLICY processor_queue_{action} ON public.pending_alert_evaluations')
    op.execute('REVOKE SELECT, DELETE, UPDATE (observation_ids) ON public.pending_alert_evaluations FROM patient_monitoring_alert_processor')
    op.execute('DROP FUNCTION public.app_due_alert_jobs(timestamptz,integer)')
    op.execute('DROP FUNCTION public.app_queue_alert_job(uuid,uuid[],timestamptz)')
