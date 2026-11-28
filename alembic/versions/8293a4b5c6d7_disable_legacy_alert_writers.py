"""Disable obsolete synchronous device alert writers."""
from alembic import op
revision = '8293a4b5c6d7'
down_revision = '718293a4b5c6'
branch_labels = None
depends_on = None
SIGNATURES = ('app_insert_device_alert(uuid,uuid,text,text,timestamptz,timestamptz)',
              'app_reconcile_device_alerts(uuid,uuid,timestamptz)',
              'app_valid_device_alerts(uuid,uuid,timestamptz)')

def upgrade():
    for signature in SIGNATURES:
        op.execute(f'REVOKE EXECUTE ON FUNCTION public.{signature} FROM PUBLIC, patient_monitoring_runtime')
    op.execute('DROP POLICY alert_device_insert ON public.alerts')
    op.execute('DROP POLICY alert_device_retract ON public.alerts')

def downgrade():
    raise RuntimeError('Legacy device alert writers must not be re-enabled automatically')
