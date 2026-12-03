"""Populate audit purposes before hashing new events; preserve historical entries."""
from alembic import op

revision = '123c4d5e6f70'
down_revision = '012b3c4d5e6f'
branch_labels = None
depends_on = None


def upgrade():
    op.execute('''CREATE FUNCTION public.app_audit_fill_purpose() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
    BEGIN
      IF NEW.reason IS NOT NULL AND btrim(NEW.reason) <> '' THEN RETURN NEW; END IF;
      NEW.reason := CASE NEW.action
        WHEN 'patient_metadata_read' THEN 'care_team_patient_review'
        WHEN 'patient_aggregates_read' THEN 'clinical_measurement_review'
        WHEN 'patient_alerts_read' THEN 'clinical_alert_review'
        WHEN 'patient_fhir_export' THEN 'clinical_data_export'
        WHEN 'alert_acknowledge' THEN 'clinician_acknowledgement'
        WHEN 'alert_resolve' THEN 'clinician_resolution'
        WHEN 'consent_revoked' THEN 'consent_revocation_requested'
        WHEN 'audit_events_read' THEN 'audit_review'
        WHEN 'audit_chain_verified' THEN 'audit_integrity_review'
        ELSE NEW.reason END;
      IF NEW.action = 'patient_emergency_read' THEN
        SELECT g.reason INTO NEW.reason FROM public.break_glass_grants g
        WHERE g.tenant_id=NEW.tenant_id AND g.staff_id=NEW.actor_id
          AND g.patient_id=NEW.patient_id
          AND g.granted_at <= public.app_authorization_now()
          AND g.expires_at > public.app_authorization_now()
        ORDER BY g.granted_at DESC, g.id DESC LIMIT 1;
        IF NEW.reason IS NULL THEN
          RAISE EXCEPTION 'active emergency grant required' USING ERRCODE='42501';
        END IF;
      END IF;
      RETURN NEW;
    END $$''')
    op.execute('REVOKE ALL ON FUNCTION public.app_audit_fill_purpose() FROM PUBLIC')
    # PostgreSQL executes same-kind triggers alphabetically: fill before hash.
    op.execute('CREATE TRIGGER audit_fill_purpose BEFORE INSERT ON public.audit_events FOR EACH ROW EXECUTE FUNCTION public.app_audit_fill_purpose()')


def downgrade():
    op.execute('DROP TRIGGER audit_fill_purpose ON public.audit_events')
    op.execute('DROP FUNCTION public.app_audit_fill_purpose()')
