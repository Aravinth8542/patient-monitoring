"""Resolve clinician aggregate access once per statement."""
from alembic import op

revision = 'b5c6d7e8f901'
down_revision = 'a4b5c6d7e8f9'
branch_labels = None
depends_on = None


def upgrade():
    # No caller-supplied identity; reuse the signed transaction context.
    op.execute("""CREATE FUNCTION public.app_aggregate_readable_patients()
        RETURNS SETOF uuid LANGUAGE plpgsql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, public AS $$
        DECLARE t uuid; s uuid; at_time timestamptz;
        BEGIN
          t := public.app_current_tenant();
          s := public.app_current_staff();
          IF t IS NULL OR s IS NULL OR public.app_staff_role() IS DISTINCT FROM 'clinician'
          THEN RETURN; END IF;
          at_time := public.app_authorization_now();
          RETURN QUERY
            SELECT p.id FROM public.patients p
            JOIN (
              SELECT c.patient_id FROM public.care_team_memberships c
              WHERE c.tenant_id=t AND c.staff_id=s
              UNION
              SELECT g.patient_id FROM public.break_glass_grants g
              WHERE g.tenant_id=t AND g.staff_id=s
                AND g.granted_at <= at_time AND g.expires_at > at_time
            ) permitted ON permitted.patient_id=p.id
            WHERE p.tenant_id=t AND p.consent_active;
        END $$""")
    op.execute('REVOKE ALL ON FUNCTION public.app_aggregate_readable_patients() FROM PUBLIC')
    op.execute('GRANT EXECUTE ON FUNCTION public.app_aggregate_readable_patients() TO patient_monitoring_runtime')
    for granularity in ('hourly', 'daily'):
        table = f'public.observation_{granularity}_aggregates'
        op.execute(f'''ALTER POLICY {granularity}_staff_read ON {table} USING (
            tenant_id = (SELECT public.app_current_tenant())
            AND patient_id IN (SELECT public.app_aggregate_readable_patients())
        )''')


def downgrade():
    for granularity in ('hourly', 'daily'):
        table = f'public.observation_{granularity}_aggregates'
        op.execute(f'''ALTER POLICY {granularity}_staff_read ON {table} USING (
            tenant_id = public.app_current_tenant()
            AND public.app_current_staff() IS NOT NULL
            AND EXISTS (SELECT 1 FROM public.patients p
                WHERE p.id = {table}.patient_id AND p.tenant_id = p.tenant_id
                AND p.consent_active AND public.app_staff_can_read(p.id))
        )''')
    op.execute('DROP FUNCTION public.app_aggregate_readable_patients()')
