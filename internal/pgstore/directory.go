package pgstore

// A format change retains the old discussion. A rebuild invalidates it.
// Mini App may start before the bot upgrades a schema-1 database.
const VisiblePublication = `((b.mode='thread' AND p.generation BETWEEN
	coalesce((to_jsonb(t)->>'history_from')::bigint,t.generation) AND t.generation)
	OR (b.mode='feed' AND p.generation=1))`

const AvailableMessage = `to_jsonb(p)->'missing' IS DISTINCT FROM 'true'::jsonb`

// Prefer the current thread, then an active feed, then the last retained discussion.
// The outer query supplies the review alias r.
const BestPublication = `LEFT JOIN LATERAL (
	SELECT p.chat_id,p.message FROM cpbot.publications p
	JOIN cpbot.bindings b ON (b.cluster_id,b.id)=(p.cluster_id,p.binding)
	LEFT JOIN cpbot.posts t ON (t.cluster_id,t.binding,t.teacher)=(p.cluster_id,p.binding,r.teacher)
	WHERE (p.cluster_id,p.review)=(r.cluster_id,r.id) AND b.active=1
	AND ` + AvailableMessage + ` AND ` + VisiblePublication + `
	ORDER BY CASE WHEN b.mode='feed' THEN 1 WHEN p.generation=t.generation THEN 0 ELSE 2 END,
		b.id,p.generation DESC LIMIT 1
) pub ON true`
