"""Database-gated simulated authorization clock."""
from alembic import op
revision = 'a4b5c6d7e8f9'
down_revision = '93a4b5c6d7e8'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE app_private.authorization_clock_config (
        id integer PRIMARY KEY CHECK (id = 1), enabled boolean NOT NULL)""")
    op.execute("""INSERT INTO app_private.authorization_clock_config VALUES
        (1, current_database() = 'patient_monitoring_test')""")
    op.execute("REVOKE ALL ON app_private.authorization_clock_config FROM PUBLIC, patient_monitoring_runtime")
    op.execute("""CREATE FUNCTION public.app_authorization_now() RETURNS timestamptz
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,public AS $$
        DECLARE simulated text;
        BEGIN
          IF EXISTS (SELECT 1 FROM app_private.authorization_clock_config WHERE id=1 AND enabled) THEN
            simulated := nullif(current_setting('app.test_authorization_now', true), '');
            IF simulated IS NOT NULL THEN RETURN simulated::timestamptz; END IF;
          END IF;
          RETURN clock_timestamp();
        END $$""")
    op.execute("REVOKE ALL ON FUNCTION public.app_authorization_now() FROM PUBLIC")
    op.execute("""CREATE OR REPLACE FUNCTION public.app_staff_can_read(p_patient uuid) RETURNS boolean
    LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,public AS $$
    DECLARE t uuid; s uuid;
    BEGIN
      t := public.app_current_tenant(); s := public.app_current_staff();
      IF t IS NULL OR s IS NULL OR public.app_staff_role() IS DISTINCT FROM 'clinician' THEN RETURN false; END IF;
      IF public.app_staff_assigned(p_patient) THEN RETURN true; END IF;
      IF NOT EXISTS (SELECT 1 FROM public.patients p WHERE p.id=p_patient AND p.tenant_id=t AND p.consent_active) THEN RETURN false; END IF;
      RETURN EXISTS (
        SELECT 1 FROM public.break_glass_grants g
        WHERE g.tenant_id=t AND g.staff_id=s AND g.patient_id=p_patient
          AND g.granted_at <= public.app_authorization_now()
          AND g.expires_at > public.app_authorization_now()
      );
    END $$""")
    op.execute("""CREATE OR REPLACE FUNCTION public.app_grant_break_glass(p_patient uuid,p_reason text)
    RETURNS timestamptz LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
    DECLARE t uuid; s uuid; expiry timestamptz; granted timestamptz;
    BEGIN
      t := public.app_current_tenant(); s := public.app_current_staff();
      IF t IS NULL OR s IS NULL OR public.app_staff_role() IS DISTINCT FROM 'clinician'
         OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 10 AND 500
         OR NOT EXISTS (SELECT 1 FROM public.patients p WHERE p.id=p_patient AND p.tenant_id=t AND p.consent_active)
      THEN RAISE EXCEPTION 'emergency access denied' USING ERRCODE='42501'; END IF;
      granted := public.app_authorization_now();
      expiry := granted + interval '15 minutes';
      INSERT INTO public.break_glass_grants(tenant_id,staff_id,patient_id,reason,granted_at,expires_at)
      VALUES (t,s,p_patient,btrim(p_reason),granted,expiry);
      INSERT INTO public.audit_events(tenant_id,actor_id,patient_id,action,occurred_at,reason)
      VALUES (t,s,p_patient,'break_glass_granted',granted,btrim(p_reason));
      RETURN expiry;
    END $$""")


def downgrade():
    op.execute("""CREATE OR REPLACE FUNCTION public.app_staff_can_read(p_patient uuid) RETURNS boolean
    LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,public AS $$
    DECLARE t uuid; s uuid;
    BEGIN
      t := public.app_current_tenant(); s := public.app_current_staff();
      IF t IS NULL OR s IS NULL OR public.app_staff_role() IS DISTINCT FROM 'clinician' THEN RETURN false; END IF;
      IF public.app_staff_assigned(p_patient) THEN RETURN true; END IF;
      IF NOT EXISTS (SELECT 1 FROM public.patients p WHERE p.id=p_patient AND p.tenant_id=t AND p.consent_active) THEN RETURN false; END IF;
      RETURN EXISTS (
        SELECT 1 FROM public.break_glass_grants g
        WHERE g.tenant_id=t AND g.staff_id=s AND g.patient_id=p_patient
          AND g.expires_at > clock_timestamp()
      );
    END $$""")
    op.execute("""CREATE OR REPLACE FUNCTION public.app_grant_break_glass(p_patient uuid,p_reason text)
    RETURNS timestamptz LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
    DECLARE t uuid; s uuid; expiry timestamptz;
    BEGIN
      t := public.app_current_tenant(); s := public.app_current_staff();
      IF t IS NULL OR s IS NULL OR public.app_staff_role() IS DISTINCT FROM 'clinician'
         OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 10 AND 500
         OR NOT EXISTS (SELECT 1 FROM public.patients p WHERE p.id=p_patient AND p.tenant_id=t AND p.consent_active)
      THEN RAISE EXCEPTION 'emergency access denied' USING ERRCODE='42501'; END IF;
      expiry := clock_timestamp() + interval '15 minutes';
      INSERT INTO public.break_glass_grants(tenant_id,staff_id,patient_id,reason,expires_at)
      VALUES (t,s,p_patient,btrim(p_reason),expiry);
      INSERT INTO public.audit_events(tenant_id,actor_id,patient_id,action,occurred_at,reason)
      VALUES (t,s,p_patient,'break_glass_granted',clock_timestamp(),btrim(p_reason));
      RETURN expiry;
    END $$""")
    op.execute("DROP FUNCTION public.app_authorization_now()")
    op.execute("DROP TABLE app_private.authorization_clock_config")
