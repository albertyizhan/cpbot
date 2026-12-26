-- Install after the SQLite import so the original column list stays intact.
CREATE INDEX IF NOT EXISTS reviews_accepted_feed ON cpbot.reviews(cluster_id, created DESC, id DESC)
    WHERE status = 'accepted';
CREATE INDEX IF NOT EXISTS reviews_accepted_teacher_time
    ON cpbot.reviews(cluster_id, teacher, (coalesce(data ->> '时间', '')) DESC, id DESC)
    WHERE status = 'accepted';
CREATE INDEX IF NOT EXISTS teachers_name_chars ON cpbot.teachers USING gin (string_to_array(lower(name), NULL));
-- Broad searches can stop at the first 24 names; exact matches rank first.
CREATE INDEX IF NOT EXISTS teachers_name_order ON cpbot.teachers(name, cluster_id, id);
CREATE INDEX IF NOT EXISTS teachers_lower_name ON cpbot.teachers(lower(name)) WHERE deleted_at IS NULL;

-- Only pending jobs need an ordering key. Recompute it when a job is enqueued
-- or retried, including jobs restored from an old per-cluster backup.
CREATE OR REPLACE FUNCTION cpbot.set_job_date() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    -- Batch inserts already have the review in their SELECT.
    IF TG_OP = 'INSERT' AND NEW.review_date IS NOT NULL THEN
        RETURN NEW;
    END IF;
    SELECT data ->> '时间' INTO NEW.review_date FROM cpbot.reviews
        WHERE (cluster_id, id) = (NEW.cluster_id, NEW.review);
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION cpbot.refresh_job_dates() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (OLD.data ->> '时间') IS DISTINCT FROM (NEW.data ->> '时间') THEN
        UPDATE cpbot.jobs SET review_date = NEW.data ->> '时间'
            WHERE (cluster_id, review) = (OLD.cluster_id, OLD.id) AND state = 'pending';
    END IF;
    RETURN NULL;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM information_schema.columns
                   WHERE table_schema='cpbot' AND table_name='jobs' AND column_name='review_date') THEN
        ALTER TABLE cpbot.jobs ADD COLUMN review_date text;
        UPDATE cpbot.jobs j SET review_date = r.data ->> '时间' FROM cpbot.reviews r
            WHERE (r.cluster_id,r.id)=(j.cluster_id,j.review) AND j.state='pending';
        CREATE TRIGGER set_job_date BEFORE INSERT OR UPDATE OF state, review, cluster_id ON cpbot.jobs
            FOR EACH ROW WHEN (NEW.state='pending' AND NEW.review<>0) EXECUTE FUNCTION cpbot.set_job_date();
        CREATE TRIGGER refresh_job_dates AFTER UPDATE OF data OR DELETE ON cpbot.reviews
            FOR EACH ROW EXECUTE FUNCTION cpbot.refresh_job_dates();
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS jobs_pending_pick ON cpbot.jobs(cluster_id, binding,
    (CASE kind WHEN 'health' THEN 0 WHEN 'post' THEN 1 WHEN 'checkpost' THEN 2 ELSE 3 END),
    (coalesce(review_date, '')), review, id, due) WHERE state='pending';
CREATE INDEX IF NOT EXISTS jobs_pending_review ON cpbot.jobs(cluster_id, review) WHERE state='pending';
