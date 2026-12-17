-- subfleet v2 store schema, version 16 (operator keeps, C-8.9).
-- See docs/acceptance-contract.md section 3.
-- Applied by subfleet/store.py with journal_mode=WAL, synchronous=FULL, foreign_keys=ON.
-- Version 2 (C-3.1, additive and numbered) adds identity, label, and
-- identity_status to `lanes`; store.py migrates a version-1 database in place.

CREATE TABLE IF NOT EXISTS schema_version (
  version INTEGER NOT NULL,
  applied_at TEXT NOT NULL
);

-- C-10.1
CREATE TABLE IF NOT EXISTS lanes (
  lane_id TEXT PRIMARY KEY,
  provider TEXT NOT NULL CHECK (provider IN ('codex','claude')),
  account_key TEXT NOT NULL,
  credential_ref TEXT NOT NULL,
  credential_kind TEXT NOT NULL CHECK (credential_kind IN ('keychain-token','home','env')),
  credential_epoch INTEGER NOT NULL DEFAULT 1,
  home TEXT,
  owner TEXT NOT NULL DEFAULT 'v2' CHECK (owner IN ('v1','v2')),
  desktop INTEGER NOT NULL DEFAULT 0,
  enabled INTEGER NOT NULL DEFAULT 1,
  plan TEXT,
  -- C-10.6 (schema version 2): the identity the profile endpoint returned for
  -- this lane's own credential, "<account_uuid>:<org_uuid>"; the email label
  -- C-1.4 calls a display name and never a key; and the last identity check.
  identity TEXT,
  label TEXT,
  identity_status TEXT CHECK (identity_status IS NULL OR identity_status IN ('verified','enrolled','mismatch','unverified')),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS lanes_account ON lanes(account_key);
CREATE INDEX IF NOT EXISTS lanes_identity ON lanes(identity) WHERE identity IS NOT NULL;

-- C-9.1, C-9.8
CREATE TABLE IF NOT EXISTS readings (
  reading_id INTEGER PRIMARY KEY,
  lane_id TEXT NOT NULL REFERENCES lanes(lane_id),
  scope TEXT NOT NULL,
  window TEXT NOT NULL,
  utilization REAL CHECK (utilization IS NULL OR (utilization >= 0.0 AND utilization <= 1.0)),
  resets_at TEXT,
  label TEXT NOT NULL CHECK (label IN ('provider','stale-provider','admission-observed','local-backoff','unknown')),
  source TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  attempt_id TEXT
);
CREATE INDEX IF NOT EXISTS readings_latest ON readings(lane_id, scope, window, observed_at DESC);
CREATE INDEX IF NOT EXISTS readings_weekly_history ON readings(observed_at)
  WHERE window='seven_day' AND label IN ('provider','stale-provider');
-- Offset/fractional timestamps use parsed-time bounds in the fallback UNION.
CREATE INDEX IF NOT EXISTS readings_weekly_history_parsed ON readings(julianday(observed_at))
  WHERE window='seven_day' AND label IN ('provider','stale-provider');

-- C-9.6
CREATE TABLE IF NOT EXISTS closures (
  closure_id INTEGER PRIMARY KEY,
  lane_id TEXT NOT NULL REFERENCES lanes(lane_id),
  scope TEXT NOT NULL,
  until_at TEXT NOT NULL,
  reason TEXT NOT NULL CHECK (reason IN ('provider-limit','credits','auth-dead','operator-hold','cooldown')),
  clock_source TEXT NOT NULL CHECK (clock_source IN ('reported','guessed')),
  source_event TEXT,
  created_at TEXT NOT NULL,
  released_at TEXT
);
CREATE INDEX IF NOT EXISTS closures_active ON closures(lane_id, scope, until_at) WHERE released_at IS NULL;

-- C-4.1, C-6, C-7
CREATE TABLE IF NOT EXISTS jobs (
  job_id TEXT PRIMARY KEY,
  request_id TEXT NOT NULL UNIQUE,
  payload_digest TEXT NOT NULL,
  kind TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('queued','running','waiting','succeeded','failed','cancelled','lost')),
  wait_reason TEXT,
  next_check_at TEXT,
  task TEXT,
  tier TEXT,
  pinned_model TEXT,
  pinned_lane TEXT,
  unmeasured_reserve_reason TEXT,
  workdir TEXT NOT NULL,
  workdir_head TEXT,
  push_branch TEXT,
  push_remote TEXT,
  push_default_branch TEXT,
  push_sha TEXT,
  push_error TEXT,
  worktree TEXT,
  prompt_path TEXT NOT NULL,
  out_path TEXT,
  needs_shell INTEGER NOT NULL DEFAULT 0 CHECK (needs_shell IN (0,1)),
  -- C-5.1, D-QOS-BOOKED1 (schema version 10): `run --qos`; NULL is `utility`, the clamp.
  provider_qos TEXT CHECK (provider_qos IS NULL OR provider_qos IN ('utility','default')),
  -- C-6.28: optional session waiting on this job, for admission class only.
  waiting_session TEXT,
  sandbox TEXT NOT NULL CHECK (sandbox IN ('read-only','workspace-write')),
  -- C-12.12, D-FULL-ACCESS1 (schema version 14): `run -s danger-full-access`, on a
  -- `workspace-write` job only; 0 for every other job.
  full_access INTEGER NOT NULL DEFAULT 0 CHECK (full_access IN (0,1)),
  exclusions TEXT NOT NULL DEFAULT '[]',
  allow_desktop INTEGER NOT NULL DEFAULT 0,
  in_place INTEGER NOT NULL DEFAULT 0,
  independent INTEGER NOT NULL DEFAULT 0,
  isolated_review INTEGER NOT NULL DEFAULT 0,
  review_root TEXT,
  round_lease TEXT,
  mcp_servers TEXT NOT NULL DEFAULT '[]',
  parent_job_id TEXT REFERENCES jobs(job_id),
  caller_session TEXT,
  caller_family TEXT CHECK (caller_family IS NULL OR caller_family IN ('claude','codex')),
  allow_same_family INTEGER NOT NULL DEFAULT 0 CHECK (allow_same_family IN (0,1)),
  caller_pid INTEGER,
  review_subject TEXT,
  review_round INTEGER CHECK (review_round IS NULL OR review_round BETWEEN 1 AND 4),
  name TEXT,
  policy_hash TEXT,
  max_attempts INTEGER NOT NULL DEFAULT 3,
  max_wall_s INTEGER NOT NULL DEFAULT 21600,
  max_tokens_observed INTEGER,
  accepted_attempt_id TEXT,
  rc INTEGER,
  export_error TEXT,
  cancel_requested_at TEXT,
  created_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT
);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state, created_at DESC);
CREATE INDEX IF NOT EXISTS jobs_caller ON jobs(caller_session, created_at DESC);
CREATE INDEX IF NOT EXISTS jobs_review_subject ON jobs(review_subject) WHERE review_subject IS NOT NULL;
CREATE INDEX IF NOT EXISTS jobs_parent ON jobs(parent_job_id);
-- C-3.7: the capacity snapshot reads every job in this order; without an index
-- SQLite sorts the table in a temp file (about 3 MB a snapshot on the live store).
CREATE INDEX IF NOT EXISTS jobs_created ON jobs(created_at);

-- C-8.9: independent of jobs, as a keep can also cover a retired job's archive.
CREATE TABLE IF NOT EXISTS retention_keeps (
  job_id TEXT PRIMARY KEY,
  reason TEXT NOT NULL,
  kept_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  released_at TEXT,
  released_by TEXT,
  release_reason TEXT
);
CREATE INDEX IF NOT EXISTS retention_keeps_active ON retention_keeps(job_id) WHERE released_at IS NULL;
-- Earlier, completed keeps of jobs kept again.
CREATE TABLE IF NOT EXISTS retention_keep_history (
  job_id TEXT NOT NULL,
  reason TEXT NOT NULL,
  kept_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  released_at TEXT NOT NULL,
  released_by TEXT NOT NULL,
  release_reason TEXT NOT NULL
);

-- C-8.5: these audit/ownership rows survive job retention. A claim is durable
-- before network I/O; one job can attempt a push only once, including replay.
-- Ownership is keyed on the repository however its URL is spelled
-- (`host_push.ownership_key`) and on the branch casefolded and NFC-normalized
-- (`host_push.fold`); `branch` and `remote` keep the spellings pushed.
CREATE TABLE IF NOT EXISTS job_owned_branches (
  remote_key TEXT NOT NULL,
  branch_key TEXT NOT NULL,
  branch TEXT NOT NULL,
  remote TEXT NOT NULL,
  family_job_id TEXT NOT NULL,
  job_id TEXT NOT NULL,
  sha TEXT,
  claimed_at TEXT NOT NULL,
  PRIMARY KEY (remote_key, branch_key)
);
-- `pushing_at` is committed immediately before `git push`: a pending row
-- without it sent nothing and is verified again (`intakes` times at most 3).
CREATE TABLE IF NOT EXISTS job_pushes (
  job_id TEXT PRIMARY KEY,
  branch TEXT NOT NULL,
  remote TEXT NOT NULL,
  sha TEXT,
  started_at TEXT NOT NULL,
  intakes INTEGER NOT NULL DEFAULT 1,
  pushing_at TEXT,
  finished_at TEXT,
  result TEXT NOT NULL CHECK (result IN ('pending','succeeded','failed')),
  error TEXT
);

-- C-4.2, C-5
CREATE TABLE IF NOT EXISTS attempts (
  attempt_id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL REFERENCES jobs(job_id),
  seq INTEGER NOT NULL,
  lane_id TEXT NOT NULL REFERENCES lanes(lane_id),
  model_requested TEXT NOT NULL,
  has_shell INTEGER CHECK (has_shell IN (0,1)),
  capability TEXT CHECK (capability IN ('none','commands','writable')),
  publish_denied INTEGER CHECK (publish_denied IN (0,1)),
  model_served TEXT,
  attestation TEXT NOT NULL DEFAULT 'unattested' CHECK (attestation IN ('attested','mismatch','unattested')),
  state TEXT NOT NULL CHECK (state IN ('reserved','starting','running','finalizing','succeeded','failed','interrupted','lost','cancelled','quarantined')),
  guardian_pid INTEGER,
  child_pid INTEGER,
  pgid INTEGER,
  boot_id TEXT,
  proc_start TEXT,
  native_session_id TEXT,
  transcript_path TEXT,
  transcript_offset INTEGER,
  baseline_tree TEXT,
  rc INTEGER,
  signal INTEGER,
  outcome_class TEXT CHECK (outcome_class IS NULL OR outcome_class IN ('ok','limited','auth-dead','cli-too-old','content-filter','transient','unknown')),
  outcome_detail TEXT,
  evidence_json TEXT,
  killed_by TEXT,
  quarantine_reason TEXT,
  reserved_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT,
  UNIQUE (job_id, seq)
);
CREATE INDEX IF NOT EXISTS attempts_live ON attempts(state) WHERE state IN ('reserved','starting','running','finalizing');
-- C-17.4: operator snapshots include quarantine through its own indexed branch,
-- leaving attempts_live and admission's definition of in-flight unchanged.
CREATE INDEX IF NOT EXISTS attempts_quarantined ON attempts(state) WHERE state='quarantined';
CREATE INDEX IF NOT EXISTS attempts_lane ON attempts(lane_id, state);
-- C-3.7: `list_attempts` reads every attempt in this order; without an index each
-- capacity snapshot sorted the table (39 MB with its evidence on 2026-10-06) in a
-- temp file, and the 2.1.10 daemon wrote about 30 MB/s to the disk doing it.
CREATE INDEX IF NOT EXISTS attempts_reserved ON attempts(reserved_at, seq);

-- C-8.2, C-13.1
CREATE TABLE IF NOT EXISTS artifacts (
  artifact_id INTEGER PRIMARY KEY,
  attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id),
  role TEXT NOT NULL,                -- deliverable | stdout | stderr | raw-stream | lane-log | salvage | export | manifest
  path TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  bytes INTEGER NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS artifacts_attempt ON artifacts(attempt_id, role);

-- C-15. `job_id` is nullable because the v1 outbox the migration manifest
-- imports (docs/migration.md, `S/outbox.sqlite3`) holds session messages that
-- name a session and no run; every notice v2 itself writes names a job (C-15.1).
CREATE TABLE IF NOT EXISTS notices (
  notice_id INTEGER PRIMARY KEY,
  job_id TEXT REFERENCES jobs(job_id),
  session_id TEXT,
  text TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('pending','offered','acknowledged','surfaced')),
  transport TEXT,
  created_at TEXT NOT NULL,
  offered_at TEXT,
  acknowledged_at TEXT,
  wake_state TEXT CHECK (wake_state IS NULL OR wake_state IN ('claimed','delivered','undeliverable','stale')),
  wake_attempts INTEGER NOT NULL DEFAULT 0,
  wake_next_at REAL,
  wake_at REAL,
  wake_reason TEXT
);
CREATE INDEX IF NOT EXISTS notices_session ON notices(session_id, state);
CREATE INDEX IF NOT EXISTS notices_job ON notices(job_id, state);
CREATE INDEX IF NOT EXISTS notices_caller_wake ON notices(created_at, notice_id)
  WHERE job_id IS NOT NULL AND state='pending' AND wake_state IS NULL;

-- C-15.1: activity and the existing conversation wake bounds for quiet callers.
CREATE TABLE IF NOT EXISTS caller_wake_sessions (
  session_id TEXT PRIMARY KEY,
  active_at REAL NOT NULL DEFAULT 0,
  source TEXT,
  wake_streak INTEGER NOT NULL DEFAULT 0,
  last_wake_at REAL
);

-- C-11.5
CREATE TABLE IF NOT EXISTS decisions (
  decision_id INTEGER PRIMARY KEY,
  job_id TEXT NOT NULL REFERENCES jobs(job_id),
  attempt_id TEXT,
  evaluated_at TEXT NOT NULL,
  policy_hash TEXT NOT NULL,
  decision_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS decisions_job ON decisions(job_id, evaluated_at DESC);

-- C-6.3 leases, among them: lane:<lane id>:slot:<n> (a turn's: slot:turn-<n>, C-26.9) | out:<path> | session:<id>
--   | worktree:<folder>: a detached writer's, or retention's fence (C-8.4); it holds the folder alone (C-6.5)
--   | worktree-turn:<folder>:<job id> and worktree-read:<folder>:<job id>: a writable and a read-only
--     conversation turn's rows, one per turn, since turns share a folder (C-24.5, `subfleet/folders.py`)
--   | conversation:<id> and native:<provider>:<session id>: one turn per conversation and one writer
--     per native session (C-26.3). A <folder> is spelled one way (`folders.canonical`, C-6.5).
--   | task-hold:<task>: an operator's hold on a task at admission (C-11.10), holder `operator: <note>`,
--     `expires_at` its end; no attempt or job holds one, and no reaper removes it (`subfleet/task_holds.py`).
CREATE TABLE IF NOT EXISTS leases (
  lease_key TEXT PRIMARY KEY,
  holder TEXT NOT NULL,              -- attempt id or job id
  acquired_at TEXT NOT NULL,
  expires_at TEXT
);

-- C-19.1
CREATE TABLE IF NOT EXISTS actions (
  action_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  op_key TEXT NOT NULL UNIQUE,
  subject TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('pending','executing','confirmed','failed','unknown')),
  request_json TEXT,
  result_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- C-3.2 append-only
CREATE TABLE IF NOT EXISTS events (
  event_id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  kind TEXT NOT NULL,
  job_id TEXT,
  attempt_id TEXT,
  lane_id TEXT,
  data_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_job ON events(job_id, event_id);
CREATE INDEX IF NOT EXISTS events_kind ON events(kind, event_id DESC);
-- C-3.7: the newest probe record of a holder in one index step, not a walk of every
-- probe.state event (6.5k on 2026-09-25, 8-14 ms per lookup, one lookup per probe
-- lease per capacity view). Only payloads SQLite reads as JSON are indexed: the
-- index evaluates json_extract, which raises on anything else, and one such row
-- must not stop the store opening or a probe record being written.
CREATE INDEX IF NOT EXISTS events_probe_holder ON events(json_extract(data_json,'$.holder'), event_id DESC)
  WHERE kind='probe.state' AND json_valid(data_json);
-- C-3.7: every event whose payload json_valid refuses: a NaN or an Infinity, which
-- json.dumps writes and json.loads reads, or a row that is not JSON at all. A query
-- that filters on JSON in SQL also reads these few rows and parses them in Python,
-- as every such read did before it moved into SQL.
CREATE INDEX IF NOT EXISTS events_not_json ON events(kind, event_id DESC) WHERE NOT json_valid(data_json);
-- C-11.8, C-15.8: the pin notice a `job.pin_noticed` event names, so naming a
-- listed notice's job is one index step per notice, however many pins had no one
-- to tell (their events name none) and however long the history. The CASE keeps
-- json_extract off a payload json_valid refuses, in the index as in the query
-- (`store.pin_notice_jobs`). `kind` leads so that, with no statistics (nothing
-- here runs ANALYZE), the planner prefers it to `events_kind`: two equality
-- terms to one.
CREATE INDEX IF NOT EXISTS events_pin_notice ON events(kind,
  (CASE WHEN json_valid(data_json) THEN json_extract(data_json,'$.service_notice_id') END), event_id DESC)
  WHERE kind='job.pin_noticed';
-- C-8.4 (D-NOTICE-KEEP1): the same step for the outcome notice a
-- `retention.notice_retired` event names: the service notice retention writes a
-- session when it retires a job whose notice that session never read
-- (`retention_notices`), so `notice.pending` names its job.
CREATE INDEX IF NOT EXISTS events_notice_retired ON events(kind,
  (CASE WHEN json_valid(data_json) THEN json_extract(data_json,'$.service_notice_id') END), event_id DESC)
  WHERE kind='retention.notice_retired';

-- Jobless operator messages use ping and the same notice polling/ack path.
-- A separate table is additive: v1's notices.job_id remains a required FK.
CREATE TABLE IF NOT EXISTS service_notices (
  notice_id INTEGER PRIMARY KEY,
  session_id TEXT NOT NULL,
  text TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('pending','offered','acknowledged','surfaced')),
  transport TEXT,
  created_at TEXT NOT NULL,
  offered_at TEXT,
  acknowledged_at TEXT
);
