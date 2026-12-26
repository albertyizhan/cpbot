ALTER TABLE cpbot.jobs ADD COLUMN IF NOT EXISTS target_message bigint;
-- Format switches keep earlier review locations. Only a rebuild starts a new history.
ALTER TABLE cpbot.posts ADD COLUMN IF NOT EXISTS history_from bigint;
-- A lost copy still counts as previously sent, but is no longer a usable link.
ALTER TABLE cpbot.publications ADD COLUMN IF NOT EXISTS missing boolean NOT NULL DEFAULT false;
