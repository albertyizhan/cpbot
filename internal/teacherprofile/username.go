// Package teacherprofile resolves the public Telegram username from cluster data.
package teacherprofile

// JoinPeople and Username share the same teachers (t) and people (p) aliases.
const JoinPeople = ` LEFT JOIN cpbot.people p ON (p.cluster_id,p.user_id)=(t.cluster_id,t.user_id) `

// An observed username takes precedence. A saved username can fill a gap, but
// must not point to a different known account if the teacher has a numeric ID.
const savedAvailable = `(t.user_id IS NULL OR NOT EXISTS (
	SELECT 1 FROM cpbot.people owner WHERE owner.cluster_id=t.cluster_id
	AND lower(owner.username COLLATE "C")=lower(t.username COLLATE "C") AND owner.user_id<>t.user_id
))`

const Username = `coalesce(nullif(p.username,''), CASE WHEN ` + savedAvailable + ` THEN nullif(t.username,'') END, '')`

// The character index also works for single Chinese characters. The final
// check preserves substring order, adjacency and repeated characters.
const NameMatch = `NOT $3::boolean AND t.deleted_at IS NULL
	AND string_to_array(lower(t.name),NULL) @> string_to_array(lower($2),NULL)
	AND strpos(lower(t.name),lower($2))>0`

// Search the two indexed handles independently. Callers append either an
// exact or prefix comparison. A saved handle must be the one Username displays.
const SavedUsername = `SELECT t.cluster_id,t.id,t.name FROM cpbot.teachers t` + JoinPeople + `
	WHERE t.cluster_id=ANY($1) AND t.deleted_at IS NULL AND nullif(p.username,'') IS NULL
	AND ` + savedAvailable + ` AND lower(t.username COLLATE "C")`

const ObservedUsername = `SELECT t.cluster_id,t.id,t.name FROM cpbot.people p JOIN cpbot.teachers t USING(cluster_id,user_id)
	WHERE p.cluster_id=ANY($1) AND t.deleted_at IS NULL AND lower(p.username COLLATE "C")`
