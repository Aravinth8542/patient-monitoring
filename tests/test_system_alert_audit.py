from sqlalchemy import text


def test_system_audit_writer_only_processor(db_session):
    for role in ('patient_monitoring_runtime', 'patient_monitoring_alert_processor'):
        assert db_session.execute(text('''SELECT has_function_privilege(:role,
            'public.app_record_system_alert_audit(uuid,text,timestamptz,jsonb)', 'EXECUTE')'''),
            {'role': role}).scalar_one() == (role == 'patient_monitoring_alert_processor')
