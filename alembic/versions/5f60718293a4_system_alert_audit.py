"""Authenticated processor audit writer; preserve existing hash format."""
from alembic import op

revision = '5f60718293a4'
down_revision = '4e5f60718293'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE OR REPLACE FUNCTION public.app_audit_staff_insert_guard() RETURNS trigger
      LANGUAGE plpgsql SET search_path=pg_catalog,public AS $$ BEGIN
        IF session_user = 'patient_monitoring_alert_processor' THEN
          IF NEW.actor_id IS DISTINCT FROM '00000000-0000-0000-0000-000000000000'::uuid
             OR NEW.patient_id IS NULL OR NEW.action NOT IN
                ('alert_system_create','alert_system_update','alert_system_retract','alert_system_supersede') THEN
            RAISE EXCEPTION 'invalid system audit actor' USING ERRCODE='42501';
          END IF;
        ELSIF public.app_current_staff() IS NULL OR
           NEW.actor_id <> public.app_current_staff() OR
           NEW.tenant_id <> public.app_current_tenant() THEN
          RAISE EXCEPTION 'invalid audit actor';
        END IF;
        RETURN NEW;
      END $$""")
    op.execute("""CREATE FUNCTION public.app_record_system_alert_audit(
        p_alert uuid, p_action text, p_now timestamptz, p_changes jsonb
      ) RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
      DECLARE a record; v_id uuid;
      BEGIN
        IF session_user <> 'patient_monitoring_alert_processor' OR p_action IS NULL OR
           p_action NOT IN ('create','update','retract','supersede') OR p_changes IS NULL THEN
          RAISE EXCEPTION 'invalid processor audit request' USING ERRCODE='42501';
        END IF;
        SELECT tenant_id,patient_id,status INTO a FROM public.alerts WHERE id=p_alert;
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
    op.execute('REVOKE ALL ON FUNCTION public.app_record_system_alert_audit(uuid,text,timestamptz,jsonb) FROM PUBLIC')
    # Grant execution only with the scoped processor interface in the next migration.


def downgrade():
    raise RuntimeError('System audit downgrade requires retention review')
