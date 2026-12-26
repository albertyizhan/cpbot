package bot

import (
	"context"
	"errors"
	"fmt"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"cpbot/internal/pgstore"
	"cpbot/internal/publish"
	"cpbot/internal/teacherprofile"
	"cpbot/internal/telegram"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

const maxProfilePhotos = 50

type teacherEntry struct {
	Name      string
	User      *int64
	Username  *string
	Profile   teacherprofile.Profile
	Photos    []string
	version   string
	published bool
}

// The form lives for a few minutes, not for the duration of a database lock.
// Use the row version only for this edit, never as a persistent teacher ID.
func readTeacherProfile(ctx context.Context, db queryDB, cid, id int64) (teacherEntry, error) {
	var t teacherEntry
	err := db.QueryRow(ctx, `SELECT name,coalesce(region,''),coalesce(contact,''),coalesce(bidirectional,''),
		coalesce(price,''),profile_photos,publish_profile_photos,xmin::text FROM cpbot.teachers
		WHERE (cluster_id,id)=($1,$2) AND deleted_at IS NULL`, cid, id).
		Scan(&t.Name, &t.Profile.Region, &t.Profile.Contact, &t.Profile.Bidirectional, &t.Profile.Price, &t.Photos, &t.published, &t.version)
	if errors.Is(err, pgx.ErrNoRows) {
		err = pgstore.UserError("老师不存在或已进入回收站。")
	}
	return t, err
}

func (t teacherEntry) validateCaption() error {
	if len(t.Photos) > 0 {
		body := t.Profile.Text(t.Name) + "\n\n【综合评分】10.0 / 10"
		if err := publish.ValidateProfileCaption(body); err != nil {
			return pgstore.UserError(err.Error())
		}
	}
	return nil
}

func (b *Bot) teacherAdminAction(ctx context.Context, uid int64, state panel, kind, arg string) (bool, error) {
	id, _ := strconv.ParseInt(arg, 10, 64)
	switch kind {
	case "admin.teachers", "admin.trash":
		return true, b.adminTeachers(ctx, uid, state, int(id), kind == "admin.trash")
	case "admin.teacher":
		return true, b.teacherDetail(ctx, uid, state, id, "")
	case "admin.teachernew", "admin.teacherbatch":
		state.teacher = nil
		return true, b.promptAdmin(ctx, uid, state, "admin.teachernew", "请发送一位老师的名称（1～80 字）。其余资料均可选填。", "admin")
	case "admin.tprofile":
		t, err := readTeacherProfile(ctx, b.db, state.cluster, id)
		if err != nil {
			return true, err
		}
		state.object, state.teacher = id, &t
		return true, b.teacherForm(ctx, uid, state)
	case "admin.tform", "admin.tfield", "admin.tclear", "admin.tphotos", "admin.tview", "admin.tsave":
		return true, b.teacherFormAction(ctx, uid, state, kind, arg)
	case "admin.trashdays":
		return true, b.promptAdmin(ctx, uid, state, kind, "请发送保留天数（1～3650）。", "admin.trash:0")
	case "admin.trename", "admin.tbind", "admin.tusername":
		state.object = id
		text := "发送新的老师名称（1～80 字）。"
		if kind == "admin.tbind" {
			text = "发送老师的 Telegram 数字 ID。"
		} else if kind == "admin.tusername" {
			text = "发送老师的 Telegram @用户名，或发送 - 清除登记。已绑定账号会优先使用机器人观测到的用户名。"
		}
		return true, b.promptAdmin(ctx, uid, state, kind, text, fmt.Sprintf("admin.teacher:%d", id))
	case "admin.tunbind", "admin.tdelete", "admin.tpurge":
		label := map[string]string{"admin.tunbind": "解除本人绑定", "admin.tdelete": "删除老师并清除公开评价", "admin.tpurge": "彻底删除老师和评价"}[kind]
		return true, b.show(ctx, uid, state, "确定"+label+"？", [][]choice{{{"确认", fmt.Sprintf("%syes:%d", kind, id)}}, {{"取消", fmt.Sprintf("admin.teacher:%d", id)}}})
	case "admin.tunbindyes":
		if err := b.setTeacher(ctx, uid, state.cluster, id, "tunbind", ""); err != nil {
			return true, err
		}
		return true, b.teacherDetail(ctx, uid, state, id, "已解除本人绑定。")
	case "admin.tdeleteyes":
		if err := b.trashTeacher(ctx, uid, state.cluster, id); err != nil {
			return true, err
		}
		return true, b.adminTeachers(ctx, uid, state, 0, true)
	case "admin.tpurgeyes":
		if err := b.purgeTeacher(ctx, uid, state.cluster, id); err != nil {
			return true, err
		}
		return true, b.adminTeachers(ctx, uid, state, 0, true)
	}
	return false, nil
}

func (b *Bot) teacherAdminInput(ctx context.Context, uid int64, state panel, text string, photos []telegram.Photo) (bool, error) {
	if key, ok := strings.CutPrefix(state.input, "admin.tfield:"); ok {
		if text == "" {
			return true, pgstore.UserError("请发送文字，或返回资料列表。")
		}
		return true, b.setProfileField(ctx, uid, state, key, text)
	}
	switch state.input {
	case "admin.teachernew":
		entry := teacherEntry{Name: text}
		if err := validateTeacherName(ctx, b.db, state.cluster, 0, entry.Name); err != nil {
			return true, err
		}
		state.object, state.teacher = 0, &entry
		return true, b.teacherForm(ctx, uid, state)
	case "admin.tphotos":
		if len(photos) == 0 {
			return true, pgstore.UserError("请以照片形式发送图片。")
		}
		entry := *state.teacher
		if len(entry.Photos) >= maxProfilePhotos {
			return true, pgstore.UserError("每位老师最多可发布 50 张图片。请返回资料列表或清空后重新上传。")
		}
		entry.Photos = append(entry.Photos, photos[len(photos)-1].FileID)
		state.teacher = &entry
		// Keep each received photo even if Telegram fails to refresh the count.
		state.until = time.Now().Add(10 * time.Minute)
		b.setPanel(uid, state)
		return true, b.teacherPhotos(ctx, uid, state, true)
	case "admin.trashdays":
		days, err := strconv.Atoi(text)
		if err != nil || days < 1 || days > 3650 {
			return true, pgstore.UserError("保留天数须为 1～3650 的整数。")
		}
		if err := pgx.BeginFunc(ctx, b.db, func(tx pgx.Tx) error {
			if err := setting(ctx, tx, state.cluster, "teacher_trash_days", text); err != nil {
				return err
			}
			return logAction(ctx, tx, state.cluster, uid, "设置老师回收站保留天数", days)
		}); err != nil {
			return true, err
		}
		return true, b.adminTeachers(ctx, uid, state, 0, true)
	case "admin.trename", "admin.tbind", "admin.tusername":
		if err := b.setTeacher(ctx, uid, state.cluster, state.object, strings.TrimPrefix(state.input, "admin."), text); err != nil {
			return true, err
		}
		return true, b.teacherDetail(ctx, uid, state, state.object, "老师资料已保存。")
	}
	return false, nil
}

func (b *Bot) adminTeachers(ctx context.Context, uid int64, state panel, page int, trash bool) error {
	page = max(0, page)
	rows, err := b.db.Query(ctx, `SELECT id,name FROM cpbot.teachers WHERE cluster_id=$1 AND (deleted_at IS NOT NULL)=$2 ORDER BY id LIMIT 9 OFFSET $3`, state.cluster, trash, page*8)
	if err != nil {
		return err
	}
	type item struct {
		ID   int64
		Name string
	}
	list, err := pgx.CollectRows(rows, pgx.RowToStructByPos[item])
	if err != nil {
		return err
	}
	var buttons [][]choice
	for _, t := range list[:min(len(list), 8)] {
		buttons = append(buttons, []choice{{fmt.Sprintf("%s · #%d", t.Name, t.ID), fmt.Sprintf("admin.teacher:%d", t.ID)}})
	}
	text, prefix := "👩‍🏫 老师列表", "admin.teachers:"
	if trash {
		text, prefix = "🗑 老师回收站", "admin.trash:"
		var days string
		if err := b.db.QueryRow(ctx, `SELECT coalesce((SELECT value FROM cpbot.settings WHERE (cluster_id,key)=($1,'teacher_trash_days')),'30')`, state.cluster).Scan(&days); err != nil {
			return err
		}
		text += "\n保留天数：" + days
		buttons = append(buttons, []choice{{"设置保留天数", "admin.trashdays"}})
	}
	buttons = append(buttons, navigation(page, len(list) > 8, prefix)...)
	state.input = ""
	return b.show(ctx, uid, state, text, append(buttons, []choice{{"返回管理后台", "admin"}}))
}

func (b *Bot) teacherDetail(ctx context.Context, uid int64, state panel, id int64, notice string) error {
	var t teacherEntry
	var deleted *float64
	var handle string
	var photoCount *int
	err := b.db.QueryRow(ctx, `SELECT t.name,t.user_id,t.username,t.deleted_at,coalesce(t.region,''),coalesce(t.contact,''),coalesce(t.bidirectional,''),coalesce(t.price,''),cardinality(t.profile_photos),`+teacherprofile.Username+
		` FROM cpbot.teachers t`+teacherprofile.JoinPeople+`WHERE (t.cluster_id,t.id)=($1,$2)`, state.cluster, id).
		Scan(&t.Name, &t.User, &t.Username, &deleted, &t.Profile.Region, &t.Profile.Contact, &t.Profile.Bidirectional, &t.Profile.Price, &photoCount, &handle)
	if errors.Is(err, pgx.ErrNoRows) {
		return pgstore.UserError("老师不存在。")
	}
	if err != nil {
		return err
	}
	text := fmt.Sprintf("%s\n\n编号：#%d", t.Profile.Text(t.Name), id)
	if photoCount != nil && *photoCount > 0 {
		text += fmt.Sprintf("\n图片资料：%d 张", *photoCount)
	}
	if t.User != nil {
		text += fmt.Sprintf("\n已绑定本人账号：%d", *t.User)
	} else if t.Username != nil {
		text += "\n等待识别 @" + *t.Username
	} else {
		text += "\n未绑定本人账号，可按名称搜索。"
	}
	if handle != "" {
		text += "\n车评显示：@" + strings.TrimPrefix(handle, "@")
	} else {
		text += "\n车评用户名：暂无"
	}
	if notice != "" {
		text += "\n" + notice
	}
	var rows [][]choice
	button := func(label, action string) choice { return choice{label, fmt.Sprintf("%s:%d", action, id)} }
	if deleted != nil {
		rows = [][]choice{{button("彻底删除", "admin.tpurge")}, {{"返回回收站", "admin.trash:0"}}}
	} else {
		rows = [][]choice{{button("修改名称", "admin.trename"), button("绑定本人账号（可选）", "admin.tbind")}}
		rows = append(rows, []choice{button("修改资料", "admin.tprofile"), button("登记用户名", "admin.tusername")})
		if t.User != nil || t.Username != nil {
			rows = append(rows, []choice{button("解除本人绑定", "admin.tunbind")})
		}
		rows = append(rows, []choice{button("删除老师", "admin.tdelete")}, []choice{{"返回老师列表", "admin.teachers:0"}})
	}
	state.input = ""
	return b.show(ctx, uid, state, text, rows)
}

var teacherUsername = regexp.MustCompile(`^[a-z][a-z0-9_]{3,31}$`)

func validateTeacherName(ctx context.Context, db queryDB, cid, except int64, name string) error {
	if err := validTeacherName(name); err != nil {
		return err
	}
	var found bool
	if err := db.QueryRow(ctx, `SELECT EXISTS(SELECT 1 FROM cpbot.teachers WHERE cluster_id=$1 AND name=$2 AND id<>$3)`, cid, name, except).Scan(&found); err != nil {
		return err
	}
	if found {
		return pgstore.UserError("此老师名称已经存在。")
	}
	return nil
}

func validTeacherName(name string) error {
	if strings.TrimSpace(name) == "" || utf8.RuneCountInString(name) > 80 || strings.ContainsAny(name, "\r\n\x00") {
		return pgstore.UserError("老师名称需要 1～80 字。")
	}
	return nil
}

func (b *Bot) addTeacher(ctx context.Context, cid, actor int64, entry teacherEntry) error {
	return pgx.BeginFunc(ctx, b.db, func(tx pgx.Tx) error {
		if err := validateTeacherName(ctx, tx, cid, 0, entry.Name); err != nil {
			return err
		}
		var tid int64
		if err := tx.QueryRow(ctx, `INSERT INTO cpbot.teachers(cluster_id,name,region,contact,bidirectional,price,profile_photos,publish_profile_photos)
			VALUES($1,$2,$3,$4,$5,$6,$7,true) RETURNING id`, cid, entry.Name,
			entry.Profile.Region, entry.Profile.Contact, entry.Profile.Bidirectional, entry.Profile.Price, entry.Photos).Scan(&tid); err != nil {
			return err
		}
		if err := queueTeacherSummary(ctx, tx, cid, tid); err != nil {
			return err
		}
		return logAction(ctx, tx, cid, actor, "保存老师", tid)
	})
}

func queueTeacherSummary(ctx context.Context, tx pgx.Tx, cid, tid int64) error {
	rows, err := tx.Query(ctx, `SELECT id FROM cpbot.bindings WHERE cluster_id=$1 AND mode='thread'`, cid)
	if err != nil {
		return err
	}
	ids, err := pgx.CollectRows(rows, pgx.RowTo[int64])
	if err != nil {
		return err
	}
	for _, bid := range ids {
		if err := publish.EnsurePost(ctx, tx, cid, bid, tid); err != nil {
			return err
		}
		if err := publish.Enqueue(ctx, tx, cid, "summary", bid, tid, 0, time.Now().UnixMicro()); err != nil {
			return err
		}
	}
	return nil
}

func (b *Bot) setTeacher(ctx context.Context, uid, cid, id int64, kind, text string) error {
	err := pgx.BeginFunc(ctx, b.db, func(tx pgx.Tx) error {
		var tag pgconn.CommandTag
		var err error
		switch kind {
		case "trename":
			if err := validateTeacherName(ctx, tx, cid, id, text); err != nil {
				return err
			}
			t, loadErr := readTeacherProfile(ctx, tx, cid, id)
			if loadErr != nil {
				return loadErr
			}
			t.Name = text
			if t.published {
				if err := t.validateCaption(); err != nil {
					return err
				}
			}
			tag, err = tx.Exec(ctx, `UPDATE cpbot.teachers SET name=$3 WHERE (cluster_id,id)=($1,$2) AND deleted_at IS NULL`, cid, id, text)
		case "tbind":
			account, parseErr := strconv.ParseInt(text, 10, 64)
			if parseErr != nil || account <= 0 {
				return pgstore.UserError("请输入有效的 Telegram 数字 ID。")
			}
			tag, err = tx.Exec(ctx, `UPDATE cpbot.teachers SET user_id=$3,
				username=CASE WHEN user_id IS NULL OR user_id=$3 THEN username END
				WHERE (cluster_id,id)=($1,$2) AND deleted_at IS NULL`, cid, id, account)
		case "tusername":
			var handle *string
			if text != "-" {
				name := strings.ToLower(strings.TrimPrefix(text, "@"))
				if !teacherUsername.MatchString(name) {
					return pgstore.UserError("请输入有效的 Telegram @用户名，或发送 - 清除登记。")
				}
				handle = &name
			}
			var occupied bool
			if err := tx.QueryRow(ctx, `SELECT EXISTS(SELECT 1 FROM cpbot.teachers t JOIN cpbot.people p
				ON p.cluster_id=t.cluster_id AND lower(p.username COLLATE "C")=$3
				WHERE (t.cluster_id,t.id)=($1,$2) AND t.user_id<>p.user_id)`, cid, id, handle).Scan(&occupied); err != nil {
				return err
			}
			if occupied {
				return pgstore.UserError("此用户名属于另一个已知账号，请核对老师的数字 ID。")
			}
			tag, err = tx.Exec(ctx, `UPDATE cpbot.teachers SET username=$3
				WHERE (cluster_id,id)=($1,$2) AND deleted_at IS NULL`, cid, id, handle)
		case "tunbind":
			tag, err = tx.Exec(ctx, `UPDATE cpbot.teachers SET user_id=NULL,username=NULL WHERE (cluster_id,id)=($1,$2) AND deleted_at IS NULL`, cid, id)
		}
		if err != nil {
			return err
		}
		if tag.RowsAffected() != 1 {
			return pgstore.UserError("老师不存在或已进入回收站。")
		}
		if kind == "trename" {
			if err := queueTeacherSummary(ctx, tx, cid, id); err != nil {
				return err
			}
		}
		return logAction(ctx, tx, cid, uid, "修改老师资料", id)
	})
	var constraint *pgconn.PgError
	if errors.As(err, &constraint) && constraint.Code == "23505" {
		return pgstore.UserError("此账号已绑定其他老师，请先解除原绑定。")
	}
	return err
}

func (b *Bot) trashTeacher(ctx context.Context, uid, cid, id int64) error {
	return pgx.BeginFunc(ctx, b.db, func(tx pgx.Tx) error {
		tag, err := tx.Exec(ctx, `UPDATE cpbot.teachers SET deleted_at=extract(epoch FROM now()) WHERE (cluster_id,id)=($1,$2) AND deleted_at IS NULL`, cid, id)
		if err != nil {
			return err
		}
		if tag.RowsAffected() != 1 {
			return pgstore.UserError("老师不存在或已进入回收站。")
		}
		statements := []string{
			`UPDATE cpbot.reviews SET status='trashed',expires=NULL WHERE (cluster_id,teacher)=($1,$2)`,
			`UPDATE cpbot.jobs SET state='superseded' WHERE (cluster_id,teacher)=($1,$2) AND state IN ('pending','blocked') AND kind<>'redactpost'`,
			`UPDATE cpbot.jobs SET state='pending',due=0,error='' WHERE (cluster_id,teacher)=($1,$2)
				AND kind='redactpost' AND target_message IS NOT NULL AND state IN ('done','superseded')`,
		}
		for _, sql := range statements {
			if _, err := tx.Exec(ctx, sql, cid, id); err != nil {
				return err
			}
		}
		if err := publish.EnqueueCleanup(ctx, tx, cid, id, 0); err != nil {
			return err
		}
		return logAction(ctx, tx, cid, uid, "删除老师（移入回收站）", id)
	})
}

func (b *Bot) purgeTeacher(ctx context.Context, uid, cid, id int64) error {
	var staged []string
	err := pgx.BeginFunc(ctx, b.owner, func(tx pgx.Tx) error {
		var trash, pending bool
		err := tx.QueryRow(ctx, `SELECT EXISTS(SELECT 1 FROM cpbot.teachers WHERE (cluster_id,id)=($1,$2) AND deleted_at IS NOT NULL),
			EXISTS(SELECT 1 FROM cpbot.jobs WHERE (cluster_id,teacher)=($1,$2) AND (kind IN('redact','redactproof','redactpost','gallery','withdraw','withdrawproof') OR state IN ('sending','uncertain')) AND state NOT IN('done','superseded'))`, cid, id).Scan(&trash, &pending)
		if err != nil {
			return err
		}
		if !trash {
			return pgstore.UserError("只能彻底删除回收站中的老师。")
		}
		if pending {
			return pgstore.UserError("公开内容仍在清除或待核对，请处理相关发布任务。")
		}
		rows, err := tx.Query(ctx, `SELECT DISTINCT r.data->>'出击证明' FROM cpbot.reviews r WHERE (r.cluster_id,r.teacher)=($1,$2) AND coalesce(r.data->>'出击证明','')<>''
			AND NOT EXISTS(SELECT 1 FROM cpbot.reviews x WHERE x.cluster_id=$1 AND x.teacher<>$2 AND x.data->>'出击证明'=r.data->>'出击证明')
			AND NOT EXISTS(SELECT 1 FROM cpbot.drafts x WHERE x.cluster_id=$1 AND x.data->>'出击证明'=r.data->>'出击证明') ORDER BY 1`, cid, id)
		if err != nil {
			return err
		}
		names, err := pgx.CollectRows(rows, pgx.RowTo[string])
		if err != nil {
			return err
		}
		queries := []string{
			`UPDATE cpbot.drafts SET data=data-'老师' WHERE cluster_id=$1 AND data->>'老师'=$2::bigint::text`,
			`DELETE FROM cpbot.publications WHERE cluster_id=$1 AND review IN(SELECT id FROM cpbot.reviews WHERE (cluster_id,teacher)=($1,$2))`,
			`DELETE FROM cpbot.proof_publications WHERE cluster_id=$1 AND review IN(SELECT id FROM cpbot.reviews WHERE (cluster_id,teacher)=($1,$2))`,
			`DELETE FROM cpbot.jobs WHERE (cluster_id,teacher)=($1,$2)`,
			`DELETE FROM cpbot.posts WHERE (cluster_id,teacher)=($1,$2)`,
			`DELETE FROM cpbot.codes WHERE (cluster_id,teacher)=($1,$2)`,
			`DELETE FROM cpbot.reviews WHERE (cluster_id,teacher)=($1,$2)`,
			`DELETE FROM cpbot.teachers WHERE (cluster_id,id)=($1,$2)`,
		}
		for _, sql := range queries {
			if _, err := tx.Exec(ctx, sql, cid, id); err != nil {
				return err
			}
		}
		for _, name := range names {
			path, err := pgstore.ProofPath(b.source, cid, name)
			if err != nil {
				return err
			}
			moved, err := stageProof(path)
			if err != nil {
				return pgstore.UserError("证明图删除失败，请检查服务器文件权限后重试。")
			}
			if moved {
				staged = append(staged, path)
			}
		}
		return logAction(ctx, tx, cid, uid, "彻底删除回收站老师", id)
	})
	if err != nil {
		// A lost connection can leave the outcome of COMMIT unknown. Let
		// startup check the committed references in that case.
		if b.owner.IsClosed() {
			return err
		}
		var failed error
		for _, path := range staged {
			failed = errors.Join(failed, restoreProof(path))
		}
		if failed != nil {
			return fmt.Errorf("回滚证明图暂存：%w", failed)
		}
		return err
	}
	for _, path := range staged {
		removeStagedProof(path)
	}
	return nil
}

func (b *Bot) saveTeacherForm(ctx context.Context, uid int64, state panel) error {
	if len(state.teacher.Photos) > maxProfilePhotos {
		return pgstore.UserError("图片超过 50 张，请清空后重新上传。")
	}
	if err := state.teacher.validateCaption(); err != nil {
		return err
	}

	if state.object == 0 {
		if err := b.addTeacher(ctx, state.cluster, uid, *state.teacher); err != nil {
			return err
		}
		state.teacher = nil
		return b.adminPanel(ctx, uid, state, "老师已添加。")
	}
	profile := state.teacher.Profile
	err := pgx.BeginFunc(ctx, b.db, func(tx pgx.Tx) error {
		tag, err := tx.Exec(ctx, `UPDATE cpbot.teachers SET region=$3,contact=$4,bidirectional=$5,price=$6,profile_photos=$7,publish_profile_photos=true
			WHERE (cluster_id,id)=($1,$2) AND deleted_at IS NULL AND xmin::text=$8`, state.cluster, state.object,
			profile.Region, profile.Contact, profile.Bidirectional, profile.Price, state.teacher.Photos, state.teacher.version)
		if err != nil {
			return err
		}
		if tag.RowsAffected() != 1 {
			return pgstore.UserError("老师资料已变更或已移入回收站，本次未保存。请点「取消 / 返回」查看最新资料后再修改。")
		}
		if err := queueTeacherSummary(ctx, tx, state.cluster, state.object); err != nil {
			return err
		}
		return logAction(ctx, tx, state.cluster, uid, "修改老师资料", state.object)
	})
	if err != nil {
		return err
	}
	state.teacher = nil
	return b.teacherDetail(ctx, uid, state, state.object, "老师资料已保存。")
}

type profileField struct {
	label string
	value *string
}

func (t *teacherEntry) fields() []profileField {
	return []profileField{{"地区", &t.Profile.Region}, {"联系", &t.Profile.Contact}, {"双向", &t.Profile.Bidirectional}, {"价格", &t.Profile.Price}}
}

func (b *Bot) teacherForm(ctx context.Context, uid int64, state panel) error {
	state.input = ""
	t := state.teacher
	var rows [][]choice
	for _, f := range t.fields() {
		label := f.label
		if *f.value != "" {
			label = "✅ " + label
		}
		rows = append(rows, []choice{{label, "admin.tfield:" + f.label}})
	}
	notice := "各项均可选填。点选项目填写或修改，点「完成输入」保存。"
	photos := "图片资料"
	if len(t.Photos) > 0 {
		notice += "\n保存后，文字和图片会一起发布到老师专帖。"
		photos = fmt.Sprintf("✅ 图片资料（%d 张）", len(t.Photos))
	}
	back := "admin.teachernew"
	if state.object != 0 {
		back = fmt.Sprintf("admin.teacher:%d", state.object)
	}
	rows = append(rows, []choice{{photos, "admin.tphotos"}}, []choice{{"取消 / 返回", back}}, []choice{{"完成输入", "admin.tsave"}})
	return b.show(ctx, uid, state, t.Profile.Text(t.Name)+"\n\n"+notice, rows)
}

func (b *Bot) teacherFormAction(ctx context.Context, uid int64, state panel, kind, arg string) error {
	switch kind {
	case "admin.tsave":
		return b.saveTeacherForm(ctx, uid, state)
	case "admin.tfield":
		state.input = "admin.tfield:" + arg
		rows := [][]choice{{{"清空此项", "admin.tclear:" + arg}}, {{"返回资料列表", "admin.tform"}}}
		return b.show(ctx, uid, state, "请发送「"+arg+"」的内容，支持换行。", rows)
	case "admin.tclear":
		if arg == "photos" {
			entry := *state.teacher
			entry.Photos = nil
			state.teacher = &entry
		} else {
			return b.setProfileField(ctx, uid, state, arg, "")
		}
	case "admin.tphotos":
		return b.teacherPhotos(ctx, uid, state, false)
	case "admin.tview":
		if len(state.teacher.Photos) == 0 {
			return pgstore.UserError("还没有上传图片。")
		}
		for _, id := range state.teacher.Photos {
			if err := b.api.Call(ctx, "sendPhoto", telegram.Params{"chat_id": uid, "photo": id}, nil); err != nil {
				return err
			}
		}
		return nil
	}
	return b.teacherForm(ctx, uid, state)
}

func (b *Bot) teacherPhotos(ctx context.Context, uid int64, state panel, refresh bool) error {
	state.input = "admin.tphotos"
	rows := [][]choice{
		{{"查看图片", "admin.tview"}, {"清空图片", "admin.tclear:photos"}},
		{{"返回资料列表", "admin.tform"}},
	}
	text := fmt.Sprintf("图片资料 · %d 张\n可一次发送相册，也可逐张上传，最多 50 张。确认张数后返回资料列表，点「完成输入」将文字和图片一起发布到老师专帖。", len(state.teacher.Photos))
	return b.showPanel(ctx, uid, state, text, rows, false, refresh)
}

func (b *Bot) setProfileField(ctx context.Context, uid int64, state panel, key, value string) error {
	entry := *state.teacher
	total := 0
	for _, f := range entry.fields() {
		if f.label == key {
			*f.value = value
		}
		total += utf8.RuneCountInString(*f.value)
	}
	if total > 1500 || strings.ContainsRune(value, '\x00') {
		return pgstore.UserError("老师资料合计最多 1500 字，且不能包含空字符。")
	}
	state.teacher = &entry
	return b.teacherForm(ctx, uid, state)
}
