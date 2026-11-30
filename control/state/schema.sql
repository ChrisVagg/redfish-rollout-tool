-- The rollout state database: each pipeline's plan, every event of every pipeline, and a lock per host. PostgreSQL runs
-- this file on its first start, into an empty volume, as the owner rollout. Three accounts: rollout, the owner (make
-- state); redfish_rollout_sa, the sites' rollout workers' (make unlock too); grafana, Grafana's. Their passwords come from
-- control/state/.state.env. Temporal keeps where each pipeline's workflow is; this database keeps what it did
\getenv rollout_sa_password REDFISH_ROLLOUT_SA_PASSWORD
\getenv grafana_password GRAFANA_PASSWORD

-- Each pipeline's plan, as the plan stage saved it: what a stage runs, the hosts' inventory entries and pre-flight
-- verdicts, and the files' sha256. The workflow's activities read it here, by the pipeline's name: a plan of a few
-- thousand hosts is larger than Temporal takes as an input. Written once: redfish_rollout_sa may only add one
CREATE TABLE plans (
  pipeline text PRIMARY KEY,
  site     text NOT NULL,
  created  timestamptz NOT NULL DEFAULT now(),
  plan     jsonb NOT NULL
);

-- Every event of every pipeline, the whole of it in event: the record a report is made from. Append-only, as
-- redfish_rollout_sa may only add rows. Kept until deleted: PostgreSQL has no retention of its own
CREATE TABLE events (
  id       bigserial PRIMARY KEY,
  at       timestamptz NOT NULL,
  site     text NOT NULL,
  pipeline text NOT NULL,
  stage    text NOT NULL,
  wave     text,
  host     text NOT NULL,  -- '-' for the run's own events: its start, gates and end
  step     text NOT NULL,
  state    text NOT NULL,
  event    jsonb NOT NULL
);
CREATE INDEX ON events (host, at);
CREATE INDEX ON events (at);
CREATE INDEX ON events (pipeline, host, id DESC);  -- a host's latest event, per pipeline: pipeline_hosts

-- Where each host of a pipeline is: its latest event
CREATE VIEW host_state AS
  SELECT DISTINCT ON (pipeline, host) site, pipeline, host, stage, wave, step, state, event->>'detail' AS detail, at
  FROM events WHERE host <> '-' ORDER BY pipeline, host, id DESC;

-- The one pipeline that may touch a host. A run takes the locks of every host of its stage before it starts, or none,
-- and gives them back at its end; a host left for a person, or every host of a run that stopped halfway, keeps its
-- lock until make unlock: a lock never expires
CREATE TABLE host_locks (
  host     text PRIMARY KEY,
  site     text NOT NULL,
  pipeline text NOT NULL,
  stage    text NOT NULL,
  since    timestamptz NOT NULL DEFAULT now()
);

-- Every host of each pipeline's plan and where it is: its wave (none: the plan left it out), its state as the report
-- has it (how it ended, blocked or skipped by its pre-flight, running, or untouched), the step of its latest event, and
-- when. The pipeline dashboard counts and lists them
CREATE VIEW pipeline_hosts AS
  SELECT p.site, p.pipeline, w.key AS wave, h.host,
         coalesce(d.state, CASE WHEN e.step = 'pre-flight' AND e.state = 'block' THEN 'blocked'
                                WHEN e.step = 'pre-flight' AND e.state = 'skip' THEN 'skipped'
                                WHEN e.step IS NOT NULL THEN 'running' ELSE 'untouched' END) AS state,
         e.step, e.at
  FROM plans p CROSS JOIN LATERAL jsonb_each(p.plan->'waves') w CROSS JOIN LATERAL jsonb_array_elements_text(w.value) h(host)
  LEFT JOIN LATERAL (SELECT state FROM events WHERE pipeline = p.pipeline AND host = h.host AND step = 'done'
                     ORDER BY id DESC LIMIT 1) d ON true
  LEFT JOIN LATERAL (SELECT step, state, at FROM events WHERE pipeline = p.pipeline AND host = h.host
                     ORDER BY id DESC LIMIT 1) e ON true
  UNION ALL
  SELECT p.site, p.pipeline, NULL, v.key, CASE v.value->>'verdict' WHEN 'block' THEN 'blocked' ELSE 'skipped' END,
         'pre-flight', p.created
  FROM plans p CROSS JOIN LATERAL jsonb_each(p.plan->'verdicts') v WHERE v.value->>'verdict' <> 'go';

-- How each pipeline stands, as its report says: halted (a gate halted, or its plan blocked every host), refused (a
-- stage didn't start: a lock held, a file or the inventory changed since the plan), cancelled, running (a stage
-- started, not ended), awaiting approval, passed (a stage ended, nothing after it waits), else nothing to do. The
-- pipeline dashboard's Result and its list of pipelines read it. A workflow terminated in Temporal, which no one does
-- (make cancel), would read running
CREATE VIEW pipeline_results AS
  SELECT p.site, p.pipeline, p.created AS started, max(e.at) AS ended, CASE
    WHEN bool_or(step = 'gate' AND state = 'halted') THEN 'halted'
    WHEN bool_or(step = 'run' AND state = 'refused') THEN 'refused'
    WHEN bool_or(step = 'run' AND state = 'cancelled') THEN 'cancelled'
    WHEN count(*) FILTER (WHERE step = 'run' AND state = 'start')
         > count(*) FILTER (WHERE step = 'run' AND state = 'end') THEN 'running'
    WHEN (array_agg(step || ' ' || state ORDER BY id DESC))[1] = 'approval waiting' THEN 'awaiting approval'
    WHEN bool_or(step = 'run' AND state = 'end') THEN 'passed'
    ELSE 'nothing to do' END AS result
  FROM plans p JOIN events e ON e.pipeline = p.pipeline AND e.host = '-'
  GROUP BY p.site, p.pipeline, p.created;

-- The rollout workers: add plans and events, never change or delete one; take and give back locks
CREATE ROLE redfish_rollout_sa LOGIN PASSWORD :'rollout_sa_password';
GRANT SELECT, INSERT ON plans, events TO redfish_rollout_sa;
GRANT USAGE ON SEQUENCE events_id_seq TO redfish_rollout_sa;
GRANT SELECT ON host_state, pipeline_hosts, pipeline_results TO redfish_rollout_sa;
GRANT SELECT, INSERT, DELETE ON host_locks TO redfish_rollout_sa;

-- Grafana: reads only
CREATE ROLE grafana LOGIN PASSWORD :'grafana_password';
GRANT SELECT ON plans, events, host_state, host_locks, pipeline_hosts, pipeline_results TO grafana;
