-- Wake idle workers when work is enqueued. PostgreSQL delivers a notification
-- only after the enqueueing transaction commits, and only to sessions that are
-- listening at that moment, so workers keep polling as the fallback.
CREATE FUNCTION notify_incident_work_ready()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    PERFORM pg_notify(TG_ARGV[0], NEW.incident_id);
    RETURN NULL;
END;
$$;

CREATE TRIGGER incident_work_items_notify_ready
AFTER INSERT ON incident_work_items
FOR EACH ROW
EXECUTE FUNCTION notify_incident_work_ready('incident_collection_work_ready');

CREATE TRIGGER incident_localization_work_items_notify_ready
AFTER INSERT ON incident_localization_work_items
FOR EACH ROW
EXECUTE FUNCTION notify_incident_work_ready('incident_localization_work_ready');

CREATE TRIGGER incident_analysis_work_items_notify_ready
AFTER INSERT ON incident_analysis_work_items
FOR EACH ROW
EXECUTE FUNCTION notify_incident_work_ready('incident_analysis_work_ready');
