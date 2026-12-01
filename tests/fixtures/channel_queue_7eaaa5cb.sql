-- Frozen private channel schema from device_request_store.install at 7eaaa5cb.
-- No released or personal data. Do not derive these predicates from the current installer.
CREATE TABLE channel_requests (
 id TEXT PRIMARY KEY, epoch TEXT NOT NULL, device_id TEXT NOT NULL,
 device_name TEXT NOT NULL, instance_id TEXT NOT NULL, subject TEXT NOT NULL,
 operation TEXT NOT NULL, item_id TEXT, generation INTEGER NOT NULL,
 session_id TEXT, invocation_metadata TEXT, args TEXT NOT NULL, dedup TEXT UNIQUE, grant_revision INTEGER,
 state TEXT NOT NULL, reason TEXT, created REAL NOT NULL, deadline REAL NOT NULL,
 lease_token TEXT, lease_until REAL, receipt TEXT, ended REAL, notified INTEGER NOT NULL DEFAULT 0,
 alert_reserved INTEGER NOT NULL DEFAULT 0, callback_run TEXT NOT NULL UNIQUE,
 continuation TEXT NOT NULL, waiter TEXT, waiter_until REAL,
 removal_prior_state TEXT CHECK(removal_prior_state IN ('set','unknown')), collect_at REAL
);
CREATE INDEX chq_ready ON channel_requests(epoch,state,created);
CREATE INDEX chq_due ON channel_requests(epoch,state,deadline);
CREATE INDEX chq_retiring ON channel_requests(epoch) WHERE operation IN ('alarm.create','reminder.create','alarm.cancel','reminder.cancel') AND (ended IS NULL OR continuation IN ('pending','claimed'));
CREATE INDEX chq_callback_ready ON channel_requests(epoch,ended,id)
 WHERE ended IS NOT NULL AND continuation IN ('pending','claimed')
 AND operation IN ('alarm.create','alarm.cancel','reminder.create','reminder.cancel');
CREATE TABLE channel_epochs (epoch TEXT PRIMARY KEY, binding TEXT NOT NULL, instance TEXT NOT NULL,
 subject TEXT NOT NULL, device TEXT NOT NULL);
CREATE TABLE channel_identity (singleton INTEGER PRIMARY KEY CHECK(singleton=1), incarnation TEXT NOT NULL);
CREATE INDEX chq_attempt ON channel_requests(epoch,item_id,operation,generation DESC);
CREATE INDEX chq_item_history ON channel_requests(item_id,generation DESC);
CREATE INDEX chq_item_undisposed ON channel_requests(item_id)
 WHERE ended IS NULL OR continuation NOT IN ('sent','consumed','none');
CREATE TABLE channel_items (
 id TEXT PRIMARY KEY, epoch TEXT NOT NULL, instance_id TEXT NOT NULL,
 subject TEXT NOT NULL, device_id TEXT NOT NULL, capability TEXT NOT NULL,
 args TEXT NOT NULL, state TEXT NOT NULL, updated REAL NOT NULL, last_removal INTEGER NOT NULL DEFAULT 0,
 origin_intent TEXT, origin_session TEXT, origin_request TEXT);
CREATE INDEX chi_device ON channel_items(epoch,capability,state,updated);
CREATE TABLE channel_pushes (device_id TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX chp_budget ON channel_pushes(device_id,at);
CREATE UNIQUE INDEX chi_origin ON channel_items(origin_intent) WHERE origin_intent IS NOT NULL AND state IN ('pending','set','unknown','canceling');
CREATE INDEX chi_ensure ON channel_items(origin_intent) WHERE state!='absent';
CREATE INDEX chq_collect ON channel_requests(collect_at,id) WHERE collect_at IS NOT NULL;
CREATE TRIGGER chq_disposition AFTER UPDATE OF ended,continuation ON channel_requests
 WHEN NEW.collect_at IS NULL AND NEW.ended IS NOT NULL AND NEW.continuation IN ('sent','consumed','none')
 AND NEW.operation IN ('alarm.create','alarm.cancel','reminder.create','reminder.cancel')
 BEGIN UPDATE channel_requests SET collect_at=max(NEW.ended, CAST(strftime('%s','now') AS REAL))+604800
 WHERE id=NEW.id AND epoch=NEW.epoch AND device_id=NEW.device_id
 AND instance_id=NEW.instance_id AND subject=NEW.subject; END;
