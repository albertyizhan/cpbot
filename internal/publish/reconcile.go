package publish

import (
	"context"
	"errors"
	"strconv"
	"time"
	_ "time/tzdata"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

type executor interface {
	Exec(context.Context, string, ...any) (pgconn.CommandTag, error)
}

func Enqueue(ctx context.Context, db executor, cid int64, kind string, binding, teacher, review, generation int64) error {
	_, err := db.Exec(ctx, `INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation)
		VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT (cluster_id,kind,binding,teacher,review,generation) DO NOTHING`,
		cid, kind, binding, teacher, review, generation)
	return err
}

func (w *Worker) handleMissing(ctx context.Context, j job) error {
	return pgx.BeginFunc(ctx, w.db, func(tx pgx.Tx) error {
		// A button-only edit may hide a dead link but never initiates a rebuild.
		if j.mode == "thread" && !j.retainedReview() && j.kind != "commentbuttons" {
			missingPost := j.kind == "post" || j.kind == "checkpost" || j.kind == "summary"
			if err := rebuild(ctx, tx, j.cid, j.binding, j.teacher, missingPost); err != nil {
				return err
			}
			_, err := tx.Exec(ctx, `UPDATE cpbot.jobs SET state='superseded' WHERE (cluster_id,id)=($1,$2)`, j.cid, j.id)
			return err
		}
		// Do not delete a review location: that would turn a lost old copy
		// into a never-published review at the next inspection.
		query := `UPDATE cpbot.publications SET missing=true WHERE (cluster_id,binding,review,generation)=($1,$2,$3,$4)`
		if j.kind == "proof" {
			query = `DELETE FROM cpbot.proof_publications WHERE (cluster_id,binding,review,generation)=($1,$2,$3,$4)`
		}
		if _, err := tx.Exec(ctx, query, j.cid, j.binding, j.review, j.replica()); err != nil {
			return err
		}
		state, reason := "blocked", "原消息已丢失"
		if j.kind == "commentbuttons" {
			state = "done"
		} else if j.retainedReview() {
			reason = "旧讨论串中的消息已不存在，未向新专帖补发"
		}
		_, err := tx.Exec(ctx, `UPDATE cpbot.jobs SET state=$3,error=$4 WHERE (cluster_id,id)=($1,$2)`, j.cid, j.id, state, reason)
		return err
	})
}

func rebuild(ctx context.Context, tx pgx.Tx, cid, bid, tid int64, missingPost bool) error {
	// A missing reply or a broken order does not imply that the old text
	// post disappeared. Keep its ID in the durable cleanup queue. Album
	// covers are already tracked and removed by gallery.
	if !missingPost {
		_, err := tx.Exec(ctx, `INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,generation,target_message)
			SELECT cluster_id,'redactpost',binding,teacher,generation,message FROM cpbot.posts
			WHERE (cluster_id,binding,teacher)=($1,$2,$3) AND message IS NOT NULL
			AND message IS DISTINCT FROM (profile_album->'messages'->>0)::bigint
			ON CONFLICT DO NOTHING`, cid, bid, tid)
		if err != nil {
			return err
		}
	}
	_, err := tx.Exec(ctx, `UPDATE cpbot.posts SET message=NULL,root=NULL,history_from=NULL,generation=generation+1
		WHERE (cluster_id,binding,teacher)=($1,$2,$3)`, cid, bid, tid)
	if err != nil {
		return err
	}
	_, err = tx.Exec(ctx, `UPDATE cpbot.jobs SET state='superseded'
		WHERE (cluster_id,binding,teacher)=($1,$2,$3) AND state IN ('pending','blocked')
		AND kind NOT IN ('withdraw','withdrawproof','redact','redactproof','redactpost','gallery')`, cid, bid, tid)
	if err != nil {
		return err
	}
	return EnsurePost(ctx, tx, cid, bid, tid)
}

// A format change advances the post generation, but leaves published reviews
// in their original discussions. Only a rebuild resets this window. Aliases:
// p = post, r = review. A NULL history_from means the current generation only.
const reviewLocation = `(SELECT max(pub.generation) FROM cpbot.publications pub
	WHERE (pub.cluster_id,pub.binding,pub.review)=(p.cluster_id,p.binding,r.id)
	AND pub.generation BETWEEN coalesce(p.history_from,p.generation) AND p.generation)`

// EnsurePost seeds one teacher replica and plans the reviews still needed there.
func EnsurePost(ctx context.Context, tx pgx.Tx, cid, bid, tid int64) error {
	return ensurePosts(ctx, tx, `SELECT $1::bigint AS cluster_id,$2::bigint AS binding,$3::bigint AS teacher`, cid, bid, tid)
}

const threadTargets = `SELECT b.cluster_id,b.id AS binding,t.id AS teacher FROM cpbot.bindings b
	JOIN cpbot.teachers t USING (cluster_id)
	WHERE b.cluster_id=$1 AND b.mode='thread' AND b.active=1 AND t.deleted_at IS NULL`

// EnsureBindingPosts seeds a newly bound thread in two statements regardless of teacher count.
func EnsureBindingPosts(ctx context.Context, tx pgx.Tx, cid, bid int64) error {
	return ensurePosts(ctx, tx, threadTargets+` AND b.id=$2`, cid, bid)
}

func ensurePosts(ctx context.Context, tx pgx.Tx, targets string, args ...any) error {
	_, err := tx.Exec(ctx, `INSERT INTO cpbot.posts(cluster_id,binding,teacher) `+targets+`
		ON CONFLICT (cluster_id,binding,teacher) DO NOTHING`, args...)
	if err != nil {
		return err
	}
	_, err = tx.Exec(ctx, `WITH replicas AS (
		SELECT p.* FROM cpbot.posts p JOIN (`+targets+`) target USING(cluster_id,binding,teacher)
	)
	INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation,review_date)
		SELECT cluster_id,'post',binding,teacher,0,generation,NULL FROM replicas WHERE message IS NULL
		UNION ALL
		SELECT p.cluster_id,'comment',p.binding,p.teacher,r.id,p.generation,r.data->>'时间' FROM replicas p
		JOIN cpbot.reviews r ON (r.cluster_id,r.teacher)=(p.cluster_id,p.teacher) AND r.status='accepted'
		WHERE p.history_from IS NULL OR (`+reviewLocation+` IS NULL AND NOT EXISTS (
			SELECT 1 FROM cpbot.jobs j WHERE (j.cluster_id,j.binding,j.teacher,j.review)=(p.cluster_id,p.binding,p.teacher,r.id)
			AND j.kind='comment' AND j.generation BETWEEN p.history_from AND p.generation
			AND j.state NOT IN ('done','superseded')))
		ORDER BY binding,teacher
		ON CONFLICT (cluster_id,kind,binding,teacher,review,generation) DO NOTHING`, args...)
	return err
}

var shanghai = time.FixedZone("Asia/Shanghai", 8*3600)

func init() {
	// tzdata is embedded for Debian systems without a system timezone file.
	if location, err := time.LoadLocation("Asia/Shanghai"); err == nil {
		shanghai = location
	}
}

// ScheduleNightly catches up missed 02:30 inspection after a restart, once per cluster and date.
func (w *Worker) ScheduleNightly(ctx context.Context, now time.Time) error {
	local := now.In(shanghai)
	if local.Hour()*60+local.Minute() < 150 {
		return nil
	}
	day := local.Format("2006-01-02")
	revision, err := strconv.ParseInt(local.Format("20060102"), 10, 64)
	if err != nil {
		return err
	}
	rows, err := w.db.Query(ctx, `SELECT a.cluster_id FROM cpbot.cluster_authorizations a
		LEFT JOIN cpbot.settings s ON (s.cluster_id,s.key)=(a.cluster_id,'last_check')
		WHERE s.value IS DISTINCT FROM $1 ORDER BY a.cluster_id`, day)
	if err != nil {
		return err
	}
	clusters, err := pgx.CollectRows(rows, pgx.RowTo[int64])
	if err != nil {
		return err
	}
	for _, cid := range clusters {
		if err := pgx.BeginFunc(ctx, w.db, func(tx pgx.Tx) error {
			return scheduleCluster(ctx, tx, cid, revision, day)
		}); err != nil {
			return err
		}
	}
	return nil
}

func scheduleCluster(ctx context.Context, tx pgx.Tx, cid, revision int64, day string) error {
	_, err := tx.Exec(ctx, `INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation)
		SELECT cluster_id,'health',id,0,0,$2 FROM cpbot.bindings WHERE cluster_id=$1 AND mode='thread' AND active=1
		ON CONFLICT (cluster_id,kind,binding,teacher,review,generation) DO NOTHING`, cid, revision)
	if err != nil {
		return err
	}
	if err := ensurePosts(ctx, tx, threadTargets, cid); err != nil {
		return err
	}
	// Compare message order only within each current replica. Only damaged
	// replicas need individual rebuilds; enqueue checks against the new generations.
	const replicas = `WITH replicas AS (
		SELECT p.* FROM cpbot.posts p JOIN (` + threadTargets + `) target USING(cluster_id,binding,teacher)
	) `
	rows, err := tx.Query(ctx, replicas+`SELECT DISTINCT binding,teacher FROM (
		SELECT p.binding,p.teacher,pub.message,lag(pub.message) OVER (
			PARTITION BY p.binding,p.teacher ORDER BY r.data->>'时间',r.id) AS previous
		FROM replicas p JOIN cpbot.publications pub ON (p.cluster_id,p.binding,p.generation)=(pub.cluster_id,pub.binding,pub.generation)
		JOIN cpbot.reviews r ON (r.cluster_id,r.id,r.teacher)=(pub.cluster_id,pub.review,p.teacher)
		WHERE r.status='accepted'
	) seq WHERE previous>message ORDER BY binding,teacher`, cid)
	if err != nil {
		return err
	}
	type replica struct{ Binding, Teacher int64 }
	misplaced, err := pgx.CollectRows(rows, pgx.RowToStructByPos[replica])
	if err != nil {
		return err
	}
	for _, r := range misplaced {
		if err := rebuild(ctx, tx, cid, r.Binding, r.Teacher, false); err != nil {
			return err
		}
	}
	_, err = tx.Exec(ctx, replicas+`INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation,review_date)
		SELECT cluster_id,'checkpost' AS kind,binding,teacher,0 AS review,$2::bigint,NULL FROM replicas
		UNION ALL
		SELECT p.cluster_id,k.kind,p.binding,p.teacher,r.id,$2,r.data->>'时间'
		FROM replicas p JOIN cpbot.reviews r ON (r.cluster_id,r.teacher)=(p.cluster_id,p.teacher)
		CROSS JOIN (VALUES ('check'),('proof')) AS k(kind)
		WHERE r.status='accepted'
		AND (p.history_from IS NULL OR coalesce(`+reviewLocation+`,p.generation)=p.generation)
		AND (k.kind='check' OR EXISTS (
			SELECT 1 FROM cpbot.proof_publications proof
			WHERE (proof.cluster_id,proof.binding,proof.generation,proof.review)=(p.cluster_id,p.binding,p.generation,r.id)))
		ORDER BY binding,teacher,review,kind
		ON CONFLICT (cluster_id,kind,binding,teacher,review,generation) DO NOTHING`, cid, revision)
	if err != nil {
		return err
	}
	// Keep the latest inspection marker for each location. Publication and
	// cleanup jobs retain their keys: re-creating those could repeat a send.
	archived, err := tx.Exec(ctx, `DELETE FROM cpbot.jobs old WHERE old.cluster_id=$1
		AND old.state IN ('done','superseded') AND EXISTS(
			SELECT 1 FROM cpbot.jobs newer WHERE
			(newer.cluster_id,newer.binding,newer.teacher,newer.review,newer.kind)=
			(old.cluster_id,old.binding,old.teacher,old.review,old.kind)
			AND ((old.kind IN ('health','checkpost','check','proof')
				AND old.generation BETWEEN 20000101 AND 29991231 AND newer.generation BETWEEN 20000101 AND 29991231
				AND old.generation<newer.generation)
			OR (old.kind='summary' AND newer.id>old.id)))`, cid)
	if err != nil {
		return err
	}
	if archived.RowsAffected() > 0 {
		if _, err := tx.Exec(ctx, `INSERT INTO cpbot.settings(cluster_id,key,value) VALUES($1,'jobs_archived',$2)
			ON CONFLICT(cluster_id,key) DO UPDATE SET value=(settings.value::bigint+excluded.value::bigint)::text`,
			cid, strconv.FormatInt(archived.RowsAffected(), 10)); err != nil {
			return err
		}
	}
	_, err = tx.Exec(ctx, `INSERT INTO cpbot.settings(cluster_id,key,value) VALUES($1,'last_check',$2)
		ON CONFLICT (cluster_id,key) DO UPDATE SET value=excluded.value`, cid, day)
	return err
}

// RetryUncertain requeues only after the caller has verified the remote send failed.
func (w *Worker) RetryUncertain(ctx context.Context, cid, id, actor int64) error {
	return pgx.BeginFunc(ctx, w.db, func(tx pgx.Tx) error {
		var state string
		err := tx.QueryRow(ctx, `UPDATE cpbot.jobs j SET due=0,error='',
			state=CASE WHEN `+obsoleteReviewJob+` THEN 'superseded' ELSE 'pending' END
			WHERE (cluster_id,id)=($1,$2) AND state='uncertain' RETURNING state`, cid, id).Scan(&state)
		if errors.Is(err, pgx.ErrNoRows) {
			return jobError("任务不在待核对状态")
		}
		if err != nil {
			return err
		}
		action := "确认未发送，重试任务"
		if state == "superseded" {
			action = "确认未发送，结束已失效任务"
		}
		_, err = tx.Exec(ctx, `INSERT INTO cpbot.audit(cluster_id,actor,action,detail,created)
			VALUES($1,$2,$3,$4,extract(epoch from now()))`, cid, actor, action, strconv.FormatInt(id, 10))
		return err
	})
}

// ConfirmUncertain records a verified remote message for the replica owned by this job.
func (w *Worker) ConfirmUncertain(ctx context.Context, cid, id, actor, message int64) error {
	if message <= 0 {
		return jobError("消息 ID 必须大于 0")
	}
	return pgx.BeginFunc(ctx, w.db, func(tx pgx.Tx) error {
		j := job{cid: cid, id: id}
		var attemptGeneration *int64
		var attemptPhoto bool
		var deleted bool
		var status string
		err := tx.QueryRow(ctx, `SELECT j.kind,j.binding,j.teacher,j.review,j.generation,b.mode,b.chat_id,b.discussion,
			p.message,p.generation,j.attempt_generation,j.attempt_photo,t.deleted_at IS NOT NULL,coalesce(r.status,'') FROM cpbot.jobs j
			JOIN cpbot.bindings b ON (b.cluster_id,b.id)=(j.cluster_id,j.binding)
			LEFT JOIN cpbot.teachers t ON (t.cluster_id,t.id)=(j.cluster_id,j.teacher)
			LEFT JOIN cpbot.reviews r ON (r.cluster_id,r.id)=(j.cluster_id,j.review)
			LEFT JOIN cpbot.posts p ON (p.cluster_id,p.binding,p.teacher)=(j.cluster_id,j.binding,j.teacher)
			WHERE (j.cluster_id,j.id)=($1,$2) AND j.state='uncertain' FOR UPDATE OF j`, cid, id).
			Scan(&j.kind, &j.binding, &j.teacher, &j.review, &j.revision, &j.mode, &j.channel, &j.discussion, &j.post, &j.generation, &attemptGeneration, &attemptPhoto, &deleted, &status)
		if errors.Is(err, pgx.ErrNoRows) {
			return jobError("任务不在待核对状态")
		}
		if err != nil {
			return err
		}
		generation := j.replica()
		if attemptGeneration != nil {
			generation = *attemptGeneration
		} else if j.mode == "thread" && (j.kind == "comment" || j.kind == "post") {
			generation = j.revision
		}
		switch j.kind {
		case "gallery":
			return jobError("相册不能登记单条消息 ID。请先核对并移除本次已发出的相册，再重试。")
		case "post", "checkpost", "summary":
			if j.replica() != generation && !deleted {
				return jobError("专帖已换代，请核对旧讨论串后处理")
			}
			if j.replica() == generation {
				_, err = tx.Exec(ctx, `UPDATE cpbot.posts SET message=$4 WHERE (cluster_id,binding,teacher)=($1,$2,$3)`, j.cid, j.binding, j.teacher, message)
			}
			if err == nil && deleted {
				_, err = tx.Exec(ctx, `INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation,target_message)
					VALUES($1,'redactpost',$2,$3,0,$4,$5) ON CONFLICT(cluster_id,kind,binding,teacher,review,generation)
					DO UPDATE SET state='pending',due=0,error='',target_message=excluded.target_message`, cid, j.binding, j.teacher, generation, message)
			}
		case "proof":
			_, err = tx.Exec(ctx, `INSERT INTO cpbot.proof_publications (cluster_id,binding,review,generation,message,chat_id)
				VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT (cluster_id,binding,review,generation) DO UPDATE
				SET message=excluded.message,chat_id=excluded.chat_id`, cid, j.binding, j.review, generation, message, j.destination())
		case "comment", "check", "feed":
			_, err = tx.Exec(ctx, `INSERT INTO cpbot.publications (cluster_id,binding,review,generation,message,chat_id,photo)
				VALUES($1,$2,$3,$4,$5,$6,$7) ON CONFLICT (cluster_id,binding,review,generation) DO UPDATE
				SET message=excluded.message,chat_id=excluded.chat_id,photo=publications.photo OR excluded.photo,missing=false`, cid, j.binding, j.review, generation, message, j.destination(), attemptPhoto)
		}
		if err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, `UPDATE cpbot.jobs SET state='done',error='' WHERE (cluster_id,id)=($1,$2)`, cid, id); err != nil {
			return err
		}
		switch j.kind {
		case "post", "checkpost", "summary", "comment", "check", "feed", "proof":
			// The original request may have completed after an earlier cleanup.
			// Reopen only this location, then reconcile against the current state.
			kind := "withdraw"
			if deleted || status == "trashed" {
				kind = "redact"
			}
			if j.kind == "proof" {
				kind += "proof"
			}
			if j.review != 0 {
				if _, err := tx.Exec(ctx, `UPDATE cpbot.jobs SET state='pending',due=0,error=''
					WHERE cluster_id=$1 AND binding=$2 AND review=$3 AND generation=$4 AND kind=$5
					AND state IN ('done','superseded')`, cid, j.binding, j.review, generation, kind); err != nil {
					return err
				}
			}
			if err := EnqueueCleanup(ctx, tx, cid, j.teacher, j.review); err != nil {
				return err
			}
		}
		_, err = tx.Exec(ctx, `INSERT INTO cpbot.audit(cluster_id,actor,action,detail,created)
			VALUES($1,$2,'登记发送结果',$3,extract(epoch from now()))`, cid, actor, strconv.FormatInt(id, 10))
		return err
	})
}

// EnqueueReview adds only the newly submitted review to each publishing binding.
func EnqueueReview(ctx context.Context, tx pgx.Tx, cid, tid, rid int64) error {
	if _, err := tx.Exec(ctx, `INSERT INTO cpbot.posts(cluster_id,binding,teacher)
		SELECT cluster_id,id,$2 FROM cpbot.bindings WHERE cluster_id=$1 AND mode='thread'
		ON CONFLICT (cluster_id,binding,teacher) DO NOTHING`, cid, tid); err != nil {
		return err
	}
	if _, err := tx.Exec(ctx, `INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation)
		SELECT p.cluster_id,k.kind,p.binding,p.teacher,CASE WHEN k.kind='post' THEN 0 ELSE $3 END,p.generation
		FROM cpbot.posts p CROSS JOIN (VALUES ('post'),('comment')) AS k(kind)
		WHERE p.cluster_id=$1 AND p.teacher=$2 AND (k.kind<>'post' OR p.message IS NULL)
		UNION ALL SELECT b.cluster_id,'feed',b.id,$2,$3,1 FROM cpbot.bindings b WHERE b.cluster_id=$1 AND b.mode='feed'
		ON CONFLICT (cluster_id,kind,binding,teacher,review,generation) DO NOTHING`, cid, tid, rid); err != nil {
		return err
	}
	return nil
}

// ValidateBindings rechecks enabled targets before attempting any publication.
func (w *Worker) ValidateBindings(ctx context.Context) error {
	rows, err := w.db.Query(ctx, `SELECT b.cluster_id,b.id,b.chat_id,b.discussion,b.mode FROM cpbot.bindings b
		JOIN cpbot.cluster_authorizations a USING(cluster_id) WHERE b.active=1 ORDER BY b.cluster_id,b.id`)
	if err != nil {
		return err
	}
	var bindings []job
	for rows.Next() {
		var j job
		if err := rows.Scan(&j.cid, &j.binding, &j.channel, &j.discussion, &j.mode); err != nil {
			rows.Close()
			return err
		}
		bindings = append(bindings, j)
	}
	if err := rows.Err(); err != nil {
		return err
	}
	for _, j := range bindings {
		if err := w.checkBinding(ctx, j); err != nil {
			var problem jobError
			if !errors.As(err, &problem) {
				return err
			}
			if _, err := w.db.Exec(ctx, `UPDATE cpbot.bindings SET active=0,error=$3 WHERE (cluster_id,id)=($1,$2)`,
				j.cid, j.binding, problem.Error()); err != nil {
				return err
			}
		}
	}
	return nil
}
