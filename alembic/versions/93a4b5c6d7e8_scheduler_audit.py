"""Permit existing owner-backed scheduler to record system creation audits."""
from alembic import op
revision = "93a4b5c6d7e8"
down_revision = "8293a4b5c6d7"
branch_labels = None
depends_on = None

def upgrade():
    op.execute("""CREATE OR REPLACE FUNCTION public.app_audit_staff_insert_guard() RETURNS trigger
      LANGUAGE plpgsql SET search_path=pg_catalog,public AS $$ BEGIN
        IF session_user = pg_get_userbyid((SELECT relowner FROM pg_class
            WHERE oid = 'public.audit_events'::regclass))
           AND NEW.actor_id = '00000000-0000-0000-0000-000000000000'::uuid THEN
          IF NEW.patient_id IS NULL OR NEW.action <> 'alert_system_create' THEN
            RAISE EXCEPTION 'invalid scheduler audit' USING ERRCODE='42501';
          END IF;
        ELSIF session_user = 'patient_monitoring_alert_processor' THEN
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

def downgrade():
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
