package bot

import (
	"context"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"unicode/utf8"

	"cpbot/internal/pgstore"
	"cpbot/internal/telegram"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

type execer interface {
	Exec(context.Context, string, ...any) (pgconn.CommandTag, error)
}

func logAction(ctx context.Context, db execer, cid, actor int64, action string, detail any) error {
	_, err := db.Exec(ctx, `INSERT INTO cpbot.audit(cluster_id,actor,action,detail,created)
		VALUES($1,$2,$3,$4,extract(epoch FROM now()))`, cid, actor, action, fmt.Sprint(detail))
	return err
}

func setting(ctx context.Context, db execer, cid int64, key, value string) error {
	_, err := db.Exec(ctx, `INSERT INTO cpbot.settings(cluster_id,key,value) VALUES($1,$2,$3)
		ON CONFLICT(cluster_id,key) DO UPDATE SET value=excluded.value`, cid, key, value)
	return err
}

func (b *Bot) requireAdmin(ctx context.Context, cid, uid int64) error {
	allowed, err := b.isAdmin(ctx, cid, uid)
	if err != nil {
		return err
	}
	if !allowed {
		return pgstore.UserError("仅当前集群管理员或 superadmin 可以操作。")
	}
	return nil
}

func (b *Bot) adminClusters(ctx context.Context, uid int64) ([]cluster, error) {
	rows, err := b.db.Query(ctx, `SELECT c.id,c.name FROM cpbot.clusters c LEFT JOIN cpbot.cluster_authorizations a ON c.id=a.cluster_id
		WHERE $1 OR a.cluster_id IS NOT NULL ORDER BY c.id`, b.admins[uid])
	if err != nil {
		return nil, err
	}
	list, err := pgx.CollectRows(rows, pgx.RowToStructByPos[cluster])
	if err != nil || b.admins[uid] {
		return list, err
	}
	allowed := make([]cluster, 0)
	for _, c := range list {
		admin, err := b.isAdmin(ctx, c.ID, uid)
		if err != nil {
			return nil, err
		}
		if admin {
			allowed = append(allowed, c)
		}
	}
	return allowed, nil
}

func (b *Bot) adminMenu(ctx context.Context, uid int64, state panel, page int) error {
	list, err := b.adminClusters(ctx, uid)
	if err != nil {
		return err
	}
	if len(list) == 0 {
		return pgstore.UserError("当前没有可管理的集群。")
	}
	if len(list) == 1 {
		state.cluster = list[0].ID
		return b.adminPanel(ctx, uid, state, "")
	}
	page = min(max(page, 0), (len(list)-1)/8)
	var buttons [][]choice
	for _, c := range list[page*8 : min(len(list), (page+1)*8)] {
		buttons = append(buttons, []choice{{c.Name, fmt.Sprintf("admin.open:%d", c.ID)}})
	}
	buttons = append(buttons, navigation(page, (page+1)*8 < len(list), "admin.pick:")...)
	buttons = append(buttons, []choice{{"返回主菜单", "home"}})
	return b.show(ctx, uid, panel{message: state.message}, "选择要管理的集群", buttons)
}

func (b *Bot) adminPanel(ctx context.Context, uid int64, state panel, notice string) error {
	var name string
	var teacher, ready, review int
	var paused bool
	err := b.db.QueryRow(ctx, `SELECT name,
		(SELECT count(*) FROM cpbot.teachers WHERE cluster_id=$1 AND deleted_at IS NULL),
		(SELECT count(*) FROM cpbot.bindings WHERE cluster_id=$1 AND active=1 AND mode IN ('thread','feed')),
		(SELECT count(*) FROM cpbot.reviews WHERE cluster_id=$1 AND status='accepted'),
		EXISTS(SELECT 1 FROM cpbot.settings WHERE (cluster_id,key,value)=($1,'publishing_paused','1')) FROM cpbot.clusters WHERE id=$1`,
		state.cluster).Scan(&name, &teacher, &ready, &review, &paused)
	if err != nil {
		return err
	}
	status := "▶️ 发布队列运行中"
	if paused {
		status = "⏸ 发布已暂停"
	}
	text := fmt.Sprintf("⚙️ 管理后台 · 集群 %s\n👩‍🏫 老师 %d 位 · 📣 可用发布频道 %d 个\n📝 有效车评 %d 条 · %s", name, teacher, ready, review, status)
	if notice != "" {
		text += "\n\n" + notice
	}
	state.input = ""
	rows := [][]choice{
		{{"修改集群名称", "admin.rename"}, {"选择集群", "admin.pick:0"}},
		{{"👩‍🏫 老师列表", "admin.teachers:0"}, {"➕ 添加老师", "admin.teachernew"}},
		{{"🗑 老师回收站", "admin.trash:0"}},
		{{"📣 频道 / 群绑定", "admin.bindings:0"}, {"成员资格来源", "admin.sources:0"}},
		{{"🎯 在群判定目标", "admin.target"}, {"评论按钮", "admin.buttons"}},
		{{"🔐 管理权限", "admin.permissions:0"}},
		{{"📤 发布任务", "admin.jobs:0"}, {"🛠 车评处理", "admin.review"}},
		{{"💾 导出数据备份", "admin.export"}}, {{"返回主菜单", "home"}},
	}
	if b.admins[uid] {
		rows[len(rows)-2] = append(rows[len(rows)-2], choice{"📥 导入数据备份", "admin.import"})
	}
	return b.show(ctx, uid, state, text, rows)
}

func (b *Bot) promptAdmin(ctx context.Context, uid int64, state panel, name, text, back string) error {
	state.input = name
	return b.show(ctx, uid, state, text, [][]choice{{{"取消 / 返回", back}}})
}

func (b *Bot) adminAction(ctx context.Context, uid int64, state panel, kind, arg string) error {
	id, _ := strconv.ParseInt(arg, 10, 64)
	if kind == "admin.pick" {
		return b.adminMenu(ctx, uid, state, int(id))
	}
	if kind == "admin.open" {
		state.cluster = id
	}
	if err := b.requireAdmin(ctx, state.cluster, uid); err != nil {
		return err
	}
	if handled, err := b.permissionAction(ctx, uid, state, kind, id); handled {
		return err
	}
	switch kind {
	case "admin.open", "admin":
		return b.adminPanel(ctx, uid, state, "")
	case "admin.rename":
		return b.promptAdmin(ctx, uid, state, kind, "请发送集群名称，1～40 个可显示字符。", "admin")
	case "admin.jobs":
		return b.jobList(ctx, uid, state, int(id))
	case "admin.job":
		return b.jobDetail(ctx, uid, state, id)
	case "admin.paused", "admin.resumed":
		value, action := "1", "暂停发布"
		if kind == "admin.resumed" {
			value, action = "0", "继续发布"
		}
		err := pgx.BeginFunc(ctx, b.db, func(tx pgx.Tx) error {
			if err := setting(ctx, tx, state.cluster, "publishing_paused", value); err != nil {
				return err
			}
			return logAction(ctx, tx, state.cluster, uid, action, "")
		})
		if err != nil {
			return err
		}
		return b.jobList(ctx, uid, state, 0)
	case "admin.retry":
		var current string
		err := b.db.QueryRow(ctx, `SELECT state FROM cpbot.jobs WHERE (cluster_id,id)=($1,$2)`, state.cluster, id).Scan(&current)
		if errors.Is(err, pgx.ErrNoRows) {
			return pgstore.UserError("任务不存在。")
		}
		if err != nil {
			return err
		}
		if current == "uncertain" {
			if err := b.publisher.RetryUncertain(ctx, state.cluster, id, uid); err != nil {
				return pgstore.UserError(err.Error())
			}
		} else if current == "blocked" {
			if err := pgx.BeginFunc(ctx, b.db, func(tx pgx.Tx) error {
				if _, err := tx.Exec(ctx, `UPDATE cpbot.jobs SET state='pending',due=0,error='' WHERE (cluster_id,id,state)=($1,$2,'blocked')`, state.cluster, id); err != nil {
					return err
				}
				return logAction(ctx, tx, state.cluster, uid, "人工重试任务", id)
			}); err != nil {
				return err
			}
		} else {
			return pgstore.UserError("当前任务无需人工重试。")
		}
		return b.jobList(ctx, uid, state, 0)
	case "admin.jobdone":
		state.object = id
		return b.promptAdmin(ctx, uid, state, kind, "发送目标中已发出消息的数字 message_id。", "admin.jobs:0")
	}
	if handled, err := b.teacherAdminAction(ctx, uid, state, kind, arg); handled {
		return err
	}
	if handled, err := b.bindingAction(ctx, uid, state, kind, arg); handled {
		return err
	}
	if handled, err := b.reviewAdminAction(ctx, uid, state, kind, arg); handled {
		return err
	}
	if handled, err := b.backupAction(ctx, uid, state, kind); handled {
		return err
	}
	return pgstore.UserError("操作已失效，请返回管理后台。")
}

func (b *Bot) adminInput(ctx context.Context, message telegram.Message, state panel) error {
	uid, text := message.From.ID, strings.TrimSpace(message.Text)
	if err := b.requireAdmin(ctx, state.cluster, uid); err != nil {
		return err
	}
	switch state.input {
	case "admin.rename":
		if len(text) == 0 || utf8.RuneCountInString(text) > 40 || strings.ContainsAny(text, "\r\n\x00") {
			return pgstore.UserError("请发送 1～40 个可显示字符作为集群名称。")
		}
		err := pgx.BeginFunc(ctx, b.db, func(tx pgx.Tx) error {
			if _, err := tx.Exec(ctx, `UPDATE cpbot.clusters SET name=$2 WHERE id=$1`, state.cluster, text); err != nil {
				return err
			}
			return logAction(ctx, tx, state.cluster, uid, "集群改名", text)
		})
		if err != nil {
			return err
		}
		return b.adminPanel(ctx, uid, state, "集群名称已保存。")
	case "admin.jobdone":
		id, err := strconv.ParseInt(text, 10, 64)
		if err != nil || id <= 0 {
			return pgstore.UserError("消息 ID 必须为正整数。")
		}
		if err := b.publisher.ConfirmUncertain(ctx, state.cluster, state.object, uid, id); err != nil {
			return pgstore.UserError(err.Error())
		}
		return b.jobList(ctx, uid, state, 0)
	}
	if handled, err := b.teacherAdminInput(ctx, uid, state, text, message.Photos); handled {
		return err
	}
	if handled, err := b.bindingInput(ctx, uid, state, text); handled {
		return err
	}
	if handled, err := b.reviewAdminInput(ctx, uid, state, text); handled {
		return err
	}
	if handled, err := b.backupInput(ctx, message, state); handled {
		return err
	}
	return pgstore.UserError("操作已失效，请返回管理后台。")
}

var jobStates = map[string]string{"pending": "⏳ 待处理", "sending": "📤 请求中", "done": "✅ 完成", "blocked": "⚠️ 受阻", "uncertain": "❓ 待核对", "superseded": "已替代"}

func (b *Bot) jobList(ctx context.Context, uid int64, state panel, page int) error {
	page = max(0, page)
	var paused bool
	err := b.db.QueryRow(ctx, `SELECT EXISTS(SELECT 1 FROM cpbot.settings WHERE (cluster_id,key,value)=($1,'publishing_paused','1'))`, state.cluster).Scan(&paused)
	if err != nil {
		return err
	}
	text := "📤 发布任务 · ▶️ 运行中"
	if paused {
		text = "📤 发布任务 · ⏸ 已暂停"
	}
	var archived string
	if err := b.db.QueryRow(ctx, `SELECT coalesce((SELECT value FROM cpbot.settings WHERE (cluster_id,key)=($1,'jobs_archived')),'0')`, state.cluster).Scan(&archived); err != nil {
		return err
	}
	if archived != "0" {
		text += "\n已归档的历史巡检 / 汇总：" + archived
	}
	counts, err := b.db.Query(ctx, `SELECT state,count(*) FROM cpbot.jobs WHERE cluster_id=$1 GROUP BY state ORDER BY state`, state.cluster)
	if err != nil {
		return err
	}
	for counts.Next() {
		var status string
		var count int
		if err := counts.Scan(&status, &count); err != nil {
			counts.Close()
			return err
		}
		text += fmt.Sprintf("\n%s：%d", jobStates[status], count)
	}
	if err := counts.Err(); err != nil {
		return err
	}
	rows, err := b.db.Query(ctx, `SELECT id,state,error FROM cpbot.jobs WHERE cluster_id=$1 AND state IN ('uncertain','blocked')
		ORDER BY id LIMIT 9 OFFSET $2`, state.cluster, page*8)
	if err != nil {
		return err
	}
	type issue struct {
		ID           int64
		State, Error string
	}
	issues, err := pgx.CollectRows(rows, pgx.RowToStructByPos[issue])
	if err != nil {
		return err
	}
	var buttons [][]choice
	for _, item := range issues[:min(len(issues), 8)] {
		reason := []rune(item.Error)
		buttons = append(buttons, []choice{{fmt.Sprintf("#%d %s · %s", item.ID, jobStates[item.State], string(reason[:min(20, len(reason))])), fmt.Sprintf("admin.job:%d", item.ID)}})
	}
	buttons = append(buttons, navigation(page, len(issues) > 8, "admin.jobs:")...)
	buttons = append(buttons, []choice{{"暂停任务", "admin.paused"}, {"继续任务", "admin.resumed"}}, []choice{{"返回", "admin"}})
	state.input = ""
	return b.show(ctx, uid, state, text, buttons)
}

func (b *Bot) jobDetail(ctx context.Context, user int64, state panel, id int64) error {
	var kind, status, detail, mode, title, teacherName, reviewStatus string
	var binding, channel, teacher, review, revision int64
	var discussion, post, root, current, attempt, target *int64
	var photo bool
	err := b.db.QueryRow(ctx, `SELECT j.kind,j.state,j.error,j.binding,b.mode,b.title,b.chat_id,b.discussion,
		j.teacher,coalesce(t.name,''),j.review,coalesce(r.status,''),j.generation,j.attempt_generation,j.attempt_photo,
		p.message,p.root,p.generation,j.target_message FROM cpbot.jobs j
		JOIN cpbot.bindings b ON (b.cluster_id,b.id)=(j.cluster_id,j.binding)
		LEFT JOIN cpbot.teachers t ON (t.cluster_id,t.id)=(j.cluster_id,j.teacher)
		LEFT JOIN cpbot.reviews r ON (r.cluster_id,r.id)=(j.cluster_id,j.review)
		LEFT JOIN cpbot.posts p ON (p.cluster_id,p.binding,p.teacher)=(j.cluster_id,j.binding,j.teacher)
		WHERE (j.cluster_id,j.id)=($1,$2)`, state.cluster, id).
		Scan(&kind, &status, &detail, &binding, &mode, &title, &channel, &discussion, &teacher, &teacherName,
			&review, &reviewStatus, &revision, &attempt, &photo, &post, &root, &current, &target)
	if errors.Is(err, pgx.ErrNoRows) {
		return pgstore.UserError("任务不存在。")
	}
	if err != nil {
		return err
	}
	labels := map[string]string{"post": "创建老师主帖", "comment": "发布评价评论", "feed": "频道直发", "summary": "更新总评价", "checkpost": "巡检主帖",
		"check": "巡检评价", "health": "检查权限", "proof": "发布 / 巡检证明图", "commentbuttons": "更新评论按钮", "redactpost": "清除老师主帖", "gallery": "同步老师相册", "caption": "更新分组相册说明",
		"redact": "清除评价正文", "redactproof": "清除证明图", "withdraw": "撤下评价正文", "withdrawproof": "撤下证明图"}
	text := fmt.Sprintf("📤 任务 #%d · %s\n%s\n%s", id, labels[kind], jobStates[status], detail)
	destination := channel
	if discussion != nil {
		switch kind {
		case "comment", "check", "commentbuttons", "proof", "redact", "redactproof", "withdraw", "withdrawproof":
			destination = *discussion
		}
	}
	generation := int64(1)
	if mode == "thread" && current != nil {
		generation = *current
	}
	if attempt != nil {
		generation = *attempt
	} else if mode == "thread" && (kind == "post" || kind == "comment") {
		generation = revision
	}
	if kind == "redact" || kind == "redactproof" || kind == "withdraw" || kind == "withdrawproof" || kind == "commentbuttons" || kind == "redactpost" {
		generation = revision
	}
	text += fmt.Sprintf("\n\n绑定 #%d · %s · %s\n频道 / 群：%d\n本次请求目标：%d", binding, modes[mode], title, channel, destination)
	if discussion != nil {
		text += fmt.Sprintf("\n关联讨论组：%d", *discussion)
	}
	if teacher != 0 {
		text += fmt.Sprintf("\n老师：%s · #%d", teacherName, teacher)
	}
	if review != 0 {
		text += fmt.Sprintf("\n车评：#%d · %s", review, reviewStatus)
	}
	text += fmt.Sprintf("\n任务版本：%d\n发送代：%d", revision, generation)
	if attempt == nil {
		text += "（尚无尝试记录，按任务推定）"
	}
	if photo {
		text += "\n发送格式：图片和说明"
	}
	if current != nil {
		text += fmt.Sprintf("\n当前主帖代：%d", *current)
		if generation != *current {
			text += "\n⚠️ 此任务属于历史代，请核对原讨论串。"
		}
	}
	location := func(label string, chat int64, message *int64) {
		if message == nil {
			text += "\n" + label + "：未登记"
			return
		}
		text += fmt.Sprintf("\n%s：%d", label, *message)
		if link := telegramMessageLink(chat, *message); link != "" {
			text += "\n" + link
		}
	}
	if kind == "redactpost" && target != nil {
		location("清理目标主帖", channel, target)
	}
	if kind == "caption" {
		location("分组首图", channel, target)
	}
	if mode == "thread" {
		location("当前频道主帖", channel, post)
		if discussion != nil {
			location("当前讨论根消息", *discussion, root)
		}
	}
	if review != 0 {
		for _, table := range []string{"publications", "proof_publications"} {
			var message, chat int64
			err := b.db.QueryRow(ctx, `SELECT message,chat_id FROM cpbot.`+table+`
				WHERE (cluster_id,binding,review,generation)=($1,$2,$3,$4)`, state.cluster, binding, review, generation).Scan(&message, &chat)
			if err != nil && !errors.Is(err, pgx.ErrNoRows) {
				return err
			}
			label := fmt.Sprintf("第 %d 代正文", generation)
			if table == "proof_publications" {
				label = fmt.Sprintf("第 %d 代独立证明图", generation)
			}
			if message > 0 {
				location(label, chat, &message)
			} else {
				location(label, destination, nil)
			}
		}
	}
	var buttons [][]choice
	if status == "uncertain" {
		retry := "确认未发送，重试"
		if reviewStatus == "withdrawn" || reviewStatus == "trashed" {
			switch kind {
			case "comment", "check", "proof", "feed", "commentbuttons":
				retry = "确认未发送，结束任务"
			}
		}
		text += "\n请先核对发布目标与实际发送结果。"
		if kind == "gallery" {
			text += "\n如果相册已送达，请先移除本次未登记的图片，再重试。"
			buttons = append(buttons, []choice{{"核对完毕，重试", fmt.Sprintf("admin.retry:%d", id)}})
		} else {
			buttons = append(buttons, []choice{{retry, fmt.Sprintf("admin.retry:%d", id)}, {"已发送，登记消息 ID", fmt.Sprintf("admin.jobdone:%d", id)}})
		}
	} else if status == "blocked" {
		buttons = append(buttons, []choice{{"重试", fmt.Sprintf("admin.retry:%d", id)}})
	}
	return b.show(ctx, user, state, text, append(buttons, []choice{{"返回", "admin.jobs:0"}}))
}

func telegramMessageLink(chat, message int64) string {
	id := strconv.FormatInt(chat, 10)
	if strings.HasPrefix(id, "-100") && len(id) > 4 && message > 0 {
		return fmt.Sprintf("https://t.me/c/%s/%d", id[4:], message)
	}
	return ""
}
