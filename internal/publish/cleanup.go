package publish

import "context"

// Cleanup jobs and unverified attempts must survive a withdrawal. Only retire
// delivery jobs after it is known that no request is still outstanding.
const obsoleteReviewJob = `j.kind IN ('comment','check','proof','feed','commentbuttons') AND EXISTS (
	SELECT 1 FROM cpbot.reviews r WHERE (r.cluster_id,r.id)=(j.cluster_id,j.review)
	AND r.status IN ('withdrawn','trashed'))`

// EnqueueCleanup covers every recorded replica, including old discussion threads.
// Zero filters select all clusters, teachers or reviews. Old versions could
// confirm a new location after cleanup completed; recheck these locations once
// on upgrade or restore, then retain completed cleanup across normal restarts.
func EnqueueCleanup(ctx context.Context, db executor, cid, teacher, review int64) error {
	_, err := db.Exec(ctx, `UPDATE cpbot.jobs j SET state='superseded'
		WHERE ($1::bigint=0 OR j.cluster_id=$1) AND ($2::bigint=0 OR j.teacher=$2) AND ($3::bigint=0 OR j.review=$3)
		AND j.state IN ('pending','blocked') AND `+obsoleteReviewJob, cid, teacher, review)
	if err != nil {
		return err
	}
	_, err = db.Exec(ctx, `INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation,target_message)
		SELECT r.cluster_id,CASE WHEN t.deleted_at IS NOT NULL OR r.status='trashed' THEN 'redact' ELSE 'withdraw' END,
			p.binding,r.teacher,r.id,p.generation,NULL::bigint
		FROM cpbot.publications p JOIN cpbot.reviews r ON (r.cluster_id,r.id)=(p.cluster_id,p.review)
		JOIN cpbot.teachers t ON (t.cluster_id,t.id)=(r.cluster_id,r.teacher)
		WHERE ($1::bigint=0 OR r.cluster_id=$1) AND ($2::bigint=0 OR r.teacher=$2) AND ($3::bigint=0 OR r.id=$3)
		AND (t.deleted_at IS NOT NULL OR r.status IN ('withdrawn','trashed'))
		UNION ALL
		SELECT r.cluster_id,CASE WHEN t.deleted_at IS NOT NULL OR r.status='trashed' THEN 'redactproof' ELSE 'withdrawproof' END,
			p.binding,r.teacher,r.id,p.generation,NULL::bigint
		FROM cpbot.proof_publications p JOIN cpbot.reviews r ON (r.cluster_id,r.id)=(p.cluster_id,p.review)
		JOIN cpbot.teachers t ON (t.cluster_id,t.id)=(r.cluster_id,r.teacher)
		WHERE ($1::bigint=0 OR r.cluster_id=$1) AND ($2::bigint=0 OR r.teacher=$2) AND ($3::bigint=0 OR r.id=$3)
		AND (t.deleted_at IS NOT NULL OR r.status IN ('withdrawn','trashed'))
		UNION ALL
		SELECT p.cluster_id,'redactpost',p.binding,p.teacher,0,p.generation,p.message
		FROM cpbot.posts p JOIN cpbot.teachers t ON (t.cluster_id,t.id)=(p.cluster_id,p.teacher)
		WHERE ($1::bigint=0 OR p.cluster_id=$1) AND ($2::bigint=0 OR p.teacher=$2)
		AND t.deleted_at IS NOT NULL AND p.message IS NOT NULL
		AND p.message IS DISTINCT FROM (p.profile_album->'messages'->>0)::bigint
		ON CONFLICT(cluster_id,kind,binding,teacher,review,generation) DO UPDATE
		SET state='pending',due=0,error='',target_message=excluded.target_message
		WHERE jobs.state='superseded' OR jobs.state='done' AND NOT EXISTS (
			SELECT 1 FROM cpbot.settings s WHERE (s.cluster_id,s.key,s.value)=(excluded.cluster_id,'public_cleanup_v1','1'))`, cid, teacher, review)
	if err != nil || review != 0 {
		return err
	}
	// Older versions also queued a text edit for the same album cover.
	// Supersede it before gallery discards the last photo location.
	_, err = db.Exec(ctx, `UPDATE cpbot.jobs j SET state='superseded' FROM cpbot.posts p
		WHERE (p.cluster_id,p.binding,p.teacher)=(j.cluster_id,j.binding,j.teacher)
		AND ($1::bigint=0 OR p.cluster_id=$1) AND ($2::bigint=0 OR p.teacher=$2)
		AND j.kind='redactpost' AND j.state IN ('pending','blocked')
		AND j.target_message=(p.profile_album->'messages'->>0)::bigint`, cid, teacher)
	if err != nil {
		return err
	}
	return EnqueueGallery(ctx, db, cid, teacher)
}
