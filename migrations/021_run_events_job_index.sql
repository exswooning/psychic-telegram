-- open_runs() pairs each 'started' row with a later 'finished' one of the same job_name:
-- without this index that is a scan of every finished row per started row (196 ms on
-- l3novo's 3,798 events, every 30 s); with it, 10 ms.
CREATE INDEX IF NOT EXISTS idx_run_events_job ON run_events(job_name, event, id);
