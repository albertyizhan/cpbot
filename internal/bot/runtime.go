// Package bot owns Telegram polling and the cpbot conversation state machine.
package bot

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"cpbot/internal/pgstore"
	"cpbot/internal/publish"
	"cpbot/internal/telegram"
	"github.com/jackc/pgx/v5"
)

type Bot struct {
	db         *pgx.Conn
	api        *telegram.Client
	publisher  *publish.Worker
	me         telegram.User
	source     string
	admins     map[int64]bool
	panels     map[int64]panel
	triggers   map[[2]int64]time.Time
	miniAppURL string
}

func Run(ctx context.Context, db *pgx.Conn, api *telegram.Client, source string, admins map[int64]bool, miniAppURL string) error {
	path, err := filepath.Abs(source)
	if err != nil {
		return err
	}
	lock, err := os.OpenFile(path+".lock", os.O_CREATE|os.O_RDONLY, 0600)
	if err != nil {
		return fmt.Errorf("打开 cpbot 运行锁：%w", err)
	}
	defer lock.Close()
	if err := syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		return errors.New("SQLite 路径已有运行中的 cpbot，请停止旧进程")
	}
	var version int
	if err := db.QueryRow(ctx, `SELECT version FROM cpbot.schema_version ORDER BY version DESC LIMIT 1`).Scan(&version); err != nil || version != 1 {
		return errors.New("请先将 cpbot 数据迁入 PostgreSQL schema 1")
	}
	var owner bool
	if err := db.QueryRow(ctx, `SELECT pg_try_advisory_lock(1129333327,0)`).Scan(&owner); err != nil {
		return err
	}
	if !owner {
		return errors.New("此数据库已有运行中的 cpbot")
	}
	// Close the owning connection to release a session lock, including on shutdown.
	defer db.Close(context.Background())
	if err := pgstore.Upgrade(ctx, db); err != nil {
		return fmt.Errorf("升级车评发布记录：%w", err)
	}
	if err := recoverProofPurges(ctx, db, path); err != nil {
		return fmt.Errorf("恢复回收站证明图：%w", err)
	}
	var me telegram.User
	if err := api.Call(ctx, "getMe", telegram.Params{}, &me); err != nil {
		return fmt.Errorf("无法确认 Telegram 机器人身份：%w", err)
	}
	if me.ID <= 0 || me.Username == "" {
		return errors.New("Telegram 返回的机器人身份不完整")
	}
	me.Username = strings.ToLower(me.Username)
	worker := publish.New(db, api, me.Username, me.ID, path)
	if err := worker.Recover(ctx); err != nil {
		return err
	}
	if err := worker.ValidateBindings(ctx); err != nil {
		return fmt.Errorf("启动时无法核验绑定权限：%w", err)
	}
	commands := []telegram.Params{{"command": "start", "description": "打开主菜单"}, {"command": "cancel", "description": "取消当前操作"}}
	if err := api.Call(ctx, "setMyCommands", telegram.Params{"commands": commands}, nil); err != nil {
		return err
	}
	private := append(append([]telegram.Params{}, commands...), telegram.Params{"command": "register", "description": "使用激活码注册集群"}, telegram.Params{"command": "admin", "description": "打开集群管理后台"})
	if err := api.Call(ctx, "setMyCommands", telegram.Params{"scope": telegram.Params{"type": "all_private_chats"}, "commands": private}, nil); err != nil {
		return err
	}
	b := Bot{db: db, api: api, me: me, publisher: worker, source: path, admins: admins, panels: make(map[int64]panel), triggers: make(map[[2]int64]time.Time), miniAppURL: miniAppURL}
	slog.Info("cpbot 已启动", "username", me.Username)
	return b.poll(ctx)
}

func (b *Bot) handle(ctx context.Context, update telegram.Update) error {
	var err error
	var chat int64
	switch {
	case update.Callback != nil:
		chat = update.Callback.From.ID
		err = b.callback(ctx, *update.Callback)
	case update.Message != nil:
		msg := *update.Message
		chat = msg.Chat.ID
		if msg.Chat.Type != "private" {
			err = b.groupMessage(ctx, msg, false)
		} else if msg.From.ID > 0 {
			err = b.observePrivateTeacher(ctx, msg.From, msg.Date)
			if err == nil {
				err = b.privateMessage(ctx, msg)
			}
		}
	case update.EditedMessage != nil && update.EditedMessage.Chat.Type != "private":
		err = b.groupMessage(ctx, *update.EditedMessage, true)
	case update.ChatMember != nil:
		err = b.chatMemberUpdate(ctx, *update.ChatMember)
	case update.MyChatMember != nil:
		err = b.myChatMember(ctx, *update.MyChatMember)
	}
	var userError pgstore.UserError
	if errors.As(err, &userError) {
		return b.send(ctx, chat, userError.Error())
	}
	return err
}
