package bot

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"strconv"
	"sync"
	"time"

	"cpbot/internal/telegram"
	"github.com/jackc/pgx/v5"
)

type pollRequest struct {
	offset  int64
	timeout int
}

type pollResult struct {
	updates []telegram.Update
	err     error
}

type updateResult struct {
	id, lane int64
	err      error
}

// One execution lease protects the connection and all conversation state.
// Only interactive HTTP I/O releases it. A user's next update starts after the
// previous one finishes; publication requests retain the publisher's ownership.
func (b *Bot) poll(parent context.Context) error {
	ctx, cancel := context.WithCancel(parent)
	var workers sync.WaitGroup
	defer func() { cancel(); workers.Wait() }()
	var lease sync.Mutex
	interactive := telegram.WithIOWait(ctx, func() func() {
		// Future callers inside a transaction must retain exclusive ownership.
		if b.db.PgConn().TxStatus() != 'I' || b.db.PgConn().IsBusy() {
			return func() {}
		}
		lease.Unlock()
		return lease.Lock
	})
	var saved, finished *string
	if err := b.db.QueryRow(ctx, `SELECT
		(SELECT value FROM cpbot.settings WHERE (cluster_id,key)=(1,'offset')),
		(SELECT value FROM cpbot.settings WHERE (cluster_id,key)=(1,'poll_completed'))`).Scan(&saved, &finished); err != nil {
		return err
	}
	var offset int64
	if saved != nil {
		var err error
		offset, err = strconv.ParseInt(*saved, 10, 64)
		if err != nil || offset < 0 {
			return errors.New("数据库中的 Telegram offset 无效")
		}
	}
	completed := map[int64]bool{}
	if finished != nil {
		var ids []int64
		if err := json.Unmarshal([]byte(*finished), &ids); err != nil {
			return errors.New("数据库中的 Telegram 完成记录无效")
		}
		for _, id := range ids {
			if id >= offset {
				completed[id] = true
			}
		}
	}
	requests, replies := make(chan pollRequest), make(chan pollResult)
	workers.Add(1)
	go func() {
		defer workers.Done()
		for {
			select {
			case <-ctx.Done():
				return
			case request := <-requests:
				var result pollResult
				result.err = b.api.CallOnce(ctx, "getUpdates", telegram.Params{
					"offset": request.offset, "timeout": request.timeout, "limit": 100,
					"allowed_updates": []string{"message", "edited_message", "callback_query", "chat_member", "my_chat_member"},
				}, &result.updates)
				select {
				case replies <- result:
				case <-ctx.Done():
					return
				}
			}
		}
	}()
	done := make(chan updateResult, 100)
	known := map[int64]bool{}
	var order []int64
	lanes := map[int64][]telegram.Update{}
	start := func(update telegram.Update, lane int64) {
		workers.Add(1)
		go func() {
			defer workers.Done()
			lease.Lock()
			err := b.handle(interactive, update)
			lease.Unlock()
			select {
			case done <- updateResult{id: update.ID, lane: lane, err: err}:
			case <-ctx.Done():
			}
		}()
	}
	checkpoint := func() error {
		for len(order) > 0 && completed[order[0]] {
			id := order[0]
			order = order[1:]
			offset = id + 1
			delete(completed, id)
			delete(known, id)
		}
		ids := make([]int64, 0, len(completed))
		for id := range completed {
			ids = append(ids, id)
		}
		slices.Sort(ids)
		return pgx.BeginFunc(ctx, b.db, func(tx pgx.Tx) error {
			if err := setting(ctx, tx, 1, "offset", strconv.FormatInt(offset, 10)); err != nil {
				return err
			}
			return setting(ctx, tx, 1, "poll_completed", string(rawJSON(ids)))
		})
	}
	ticker := time.NewTicker(500 * time.Millisecond)
	defer ticker.Stop()
	var nextCleanup, nextSchedule, nextPoll time.Time
	polling := false
	for ctx.Err() == nil {
		lease.Lock()
		err := func() error {
			now := time.Now()
			if !now.Before(nextCleanup) {
				if err := b.cleanup(ctx, now); err != nil {
					return err
				}
				for user, state := range b.panels {
					if now.After(state.until) {
						delete(b.panels, user)
					}
				}
				nextCleanup = now.Add(time.Minute)
			}
			if !now.Before(nextSchedule) {
				if err := b.publisher.ScheduleNightly(ctx, now); err != nil {
					return err
				}
				nextSchedule = now.Add(time.Second)
			}
			if err := b.publisher.Tick(ctx, now); err != nil {
				return err
			}
			if !polling && !now.Before(nextPoll) {
				timeout, err := b.publisher.PollTimeout(ctx)
				if err != nil {
					return err
				}
				select {
				case requests <- pollRequest{offset, timeout}:
					polling = true
				case <-ctx.Done():
				}
			}
			return nil
		}()
		lease.Unlock()
		if err != nil {
			if ctx.Err() != nil {
				return nil
			}
			return err
		}
		select {
		case <-ctx.Done():
			return nil
		case <-ticker.C:
		case result := <-replies:
			polling = false
			if result.err != nil {
				var remote *telegram.Error
				if !errors.As(result.err, &remote) {
					if ctx.Err() != nil {
						return nil
					}
					return result.err
				}
				if remote.Code == 401 || remote.Code == 409 {
					return errors.New("Token 无效或存在另一个轮询 / Webhook 实例，请检查配置")
				}
				slog.Warn("Telegram 轮询失败", "code", remote.Code)
				nextPoll = time.Now().Add(time.Duration(max(3, remote.RetryAfter)) * time.Second)
				continue
			}
			// An unfinished early update remains unacknowledged at Telegram.
			// Bound the window to 100 and avoid spinning on its repeated batch.
			nextPoll = time.Now().Add(500 * time.Millisecond)
			lease.Lock()
			for _, update := range result.updates {
				if update.ID < offset || known[update.ID] {
					continue
				}
				known[update.ID] = true
				order = append(order, update.ID)
				if completed[update.ID] {
					continue
				}
				lane := updateLane(update)
				if _, busy := lanes[lane]; !busy {
					lanes[lane] = nil
					start(update, lane)
				} else {
					lanes[lane] = append(lanes[lane], update)
				}
			}
			var err error
			if len(order) > 0 && completed[order[0]] {
				err = checkpoint()
			}
			lease.Unlock()
			if err != nil {
				return err
			}
		case result := <-done:
			if ctx.Err() != nil {
				return nil
			}
			if result.err != nil {
				var remote *telegram.Error
				if !errors.As(result.err, &remote) {
					return fmt.Errorf("处理 Telegram 更新 %d：%w", result.id, result.err)
				}
				slog.Warn("Telegram 响应失败，不自动重放更新", "update", result.id, "code", remote.Code)
			}
			lease.Lock()
			completed[result.id] = true
			err := checkpoint()
			lease.Unlock()
			if err != nil {
				return err
			}
			if queue := lanes[result.lane]; len(queue) > 0 {
				lanes[result.lane] = queue[1:]
				start(queue[0], result.lane)
			} else {
				delete(lanes, result.lane)
			}
		}
	}
	return nil
}

func updateLane(update telegram.Update) int64 {
	switch {
	case update.Callback != nil:
		return update.Callback.From.ID
	case update.Message != nil:
		return update.Message.Chat.ID
	case update.EditedMessage != nil:
		return update.EditedMessage.Chat.ID
	case update.ChatMember != nil:
		return update.ChatMember.Chat.ID
	case update.MyChatMember != nil:
		return update.MyChatMember.Chat.ID
	}
	return 0
}
