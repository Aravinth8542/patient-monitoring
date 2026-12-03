"""Record accepted device batches in the existing protected audit chain."""
from alembic import op

revision = 'f901a2b3c4d5'
down_revision = 'e8f901a2b3c4'
branch_labels = None
depends_on = None


def upgrade():
    op.execute('''CREATE FUNCTION public.app_record_device_ingestion(p_count integer, p_now timestamptz)
    RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
    DECLARE t uuid; d uuid; p uuid; event_id uuid;
    BEGIN
      t := public.app_current_tenant();
      d := public.app_current_device();
      SELECT devices.patient_id INTO p FROM public.devices
        JOIN public.patients ON patients.id=devices.patient_id AND patients.tenant_id=devices.tenant_id
        WHERE devices.id=d AND devices.tenant_id=t AND patients.consent_active;
      IF p IS NULL OR p_count IS NULL OR p_count <= 0 OR p_now IS NULL THEN
        RAISE EXCEPTION 'invalid ingestion audit context' USING ERRCODE='42501';
      END IF;
      INSERT INTO public.audit_events(tenant_id,actor_id,patient_id,action,occurred_at,reason)
      VALUES(t,d,p,'device_ingestion',p_now,jsonb_build_object('accepted_count',p_count)::text)
      RETURNING id INTO event_id;
      RETURN event_id;
    END $$''')
    op.execute('REVOKE ALL ON FUNCTION public.app_record_device_ingestion(integer,timestamptz) FROM PUBLIC')
    op.execute('GRANT EXECUTE ON FUNCTION public.app_record_device_ingestion(integer,timestamptz) TO patient_monitoring_runtime')
    op.execute('CREATE INDEX ix_audit_tenant_sequence ON public.audit_events(tenant_id,chain_sequence DESC)')


def downgrade():
    op.execute('DROP INDEX public.ix_audit_tenant_sequence')
    op.execute('DROP FUNCTION public.app_record_device_ingestion(integer,timestamptz)')
