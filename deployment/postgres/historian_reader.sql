-- Reviewed Stage 2 permissions. Run in ScadaDB with psql -X -v ON_ERROR_STOP=1.
-- Explicit column grants do not include future columns. No data writes.
BEGIN;
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '10s';
SET LOCAL search_path = pg_catalog;

DO $guard$
BEGIN
    IF current_database() <> 'ScadaDB' OR NOT EXISTS (
        SELECT 1 FROM pg_roles WHERE rolname = 'db_agent_reader'
        AND rolcanlogin AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'Expected ScadaDB and its restricted reader';
    END IF;
END
$guard$;

GRANT SELECT (asset_id, asset_name, asset_alias, asset_class, asset_type_seq, location, is_virtual)
    ON TABLE public.lntds_assets TO db_agent_reader;

GRANT SELECT (asset_type_seq, asset_type_name, is_virtual)
    ON TABLE public.lntds_asset_types TO db_agent_reader;

GRANT SELECT (id, asset_type_seq, measurement_name, display_measurement_name, asset_tag_name, measurement_type, measurement_class, uom, to_historize, change_criteria, historize_time_interval_seconds, discrete_time_interval_seconds, stale_data_timeout)
    ON TABLE public.lntds_asset_types_measurements TO db_agent_reader;

GRANT SELECT (id, asset_id, measurement_id, meas_description)
    ON TABLE public.lntds_asset_meas_map TO db_agent_reader;

GRANT SELECT (id, asset_id, measurement_name, uom)
    ON TABLE public.lntds_asset_meas_uom_map TO db_agent_reader;

GRANT SELECT (id, meas_id, value, interprete_map)
    ON TABLE public.lntds_asset_measurement_extended TO db_agent_reader;

GRANT SELECT (id, asset_id, measurement_id, record_timestamp, transmit_timestamp, measurement_value, quality)
    ON TABLE public.lntds_analog_data TO db_agent_reader;

GRANT SELECT (id, asset_id, measurement_id, record_timestamp, transmit_timestamp, measurement_value, quality)
    ON TABLE public.lntds_discrete_data TO db_agent_reader;

GRANT SELECT (id, asset_id, measurement_name, measurement_type, record_timestamp, transmit_timestamp, measurement_value, unit_of_measurement, quality)
    ON TABLE public.lntds_latest_data TO db_agent_reader;

GRANT SELECT (id, asset_id, status_code, status_timestamp)
    ON TABLE public.lntds_asset_status TO db_agent_reader;

GRANT SELECT (status_code, status_code_group)
    ON TABLE public.lntds_asset_status_codes TO db_agent_reader;

GRANT SELECT (id, name, measurement_name, is_enabled)
    ON TABLE public.lntds_alarm_configuration TO db_agent_reader;

GRANT SELECT (id, alarm_id, alarm_notification_id, alarm_source, occurrence_timestamp_datetime, measurement_name, measurement_value)
    ON TABLE public.lntds_alarm_events TO db_agent_reader;

GRANT SELECT (id, alarm_id, alarm_source, is_acknowledged, is_cleared, cleared_timestamp, first_occurance_timestamp, last_occurance_timestamp, notification_count, alarm_severity)
    ON TABLE public.lntds_alarm_notifications TO db_agent_reader;

GRANT SELECT (id, alarm_notification_id, alarm_id, alarm_source, is_acknowledged, is_cleared, cleared_timestamp, first_occurance_timestamp, last_occurance_timestamp, notification_count, alarm_severity)
    ON TABLE public.lntds_alarm_notifications_history TO db_agent_reader;

GRANT SELECT (event_id, asset_id, description, event_timestamp, event_type, value)
    ON TABLE public.lntds_event_source TO db_agent_reader;

GRANT SELECT (id, setpoint_timestamp, active_power_set, reactive_power_set, voltage_set, frequency_set, power_factor_set, poi_active_power, poi_reactive_power, poi_voltage, poi_frequency, poi_power_factor)
    ON TABLE public.lntds_compliance_data TO db_agent_reader;

DO $verify$
DECLARE
    readable integer;
    writable integer;
BEGIN
    SELECT count(*) FILTER (WHERE has_column_privilege('db_agent_reader', c.oid, a.attnum, 'SELECT')),
           count(*) FILTER (WHERE has_column_privilege('db_agent_reader', c.oid, a.attnum, 'INSERT,UPDATE')
                                OR has_table_privilege('db_agent_reader', c.oid, 'DELETE,TRUNCATE'))
      INTO readable, writable
      FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid
     WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r','p')
       AND a.attnum > 0 AND NOT a.attisdropped;
    IF readable <> 114 OR writable <> 0 THEN
        RAISE EXCEPTION 'Expected 114 readable and 0 writable base table columns. Found %, %', readable, writable;
    END IF;
END
$verify$;
COMMIT;
