package publish

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strconv"
	"strings"
	"unicode/utf16"

	"cpbot/internal/telegram"
)

// ProfileAlbum stores the file IDs for this version and the confirmed message
// IDs of its published batches, in the same order.
type ProfileAlbum struct {
	Photos   []string `json:"photos"`
	Messages []int64  `json:"messages"`
	Previous int64    `json:"previous,omitempty"`
}

func galleryBatchSize(remaining int) int {
	if remaining == 11 {
		return 9 // Leave two photos for the final album.
	}
	return min(10, remaining)
}

func channelPostLink(channel, message int64) string {
	channelID := strings.TrimLeft(strings.TrimPrefix(strconv.FormatInt(channel, 10), "-100"), "0")
	return fmt.Sprintf("https://t.me/c/%s/%d", channelID, message)
}

func EnqueueGallery(ctx context.Context, db executor, cid, teacher int64) error {
	_, err := db.Exec(ctx, `INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation)
		SELECT p.cluster_id,'gallery',p.binding,p.teacher,0,1
		FROM cpbot.posts p JOIN cpbot.teachers t ON (p.cluster_id,p.teacher)=(t.cluster_id,t.id)
		WHERE ($1::bigint=0 OR p.cluster_id=$1) AND ($2::bigint=0 OR p.teacher=$2)
		AND (
			(t.deleted_at IS NOT NULL OR NOT t.publish_profile_photos OR coalesce(cardinality(t.profile_photos),0)=0)
				AND p.profile_album IS NOT NULL
			OR t.deleted_at IS NULL AND t.publish_profile_photos AND cardinality(t.profile_photos)>0 AND (
				p.message IS DISTINCT FROM (p.profile_album->'messages'->>0)::bigint
				OR coalesce((p.profile_album->>'previous')::bigint,0)<>0
				OR p.profile_album->'photos' IS DISTINCT FROM to_jsonb(t.profile_photos)
				OR jsonb_array_length(p.profile_album->'messages')<>cardinality(t.profile_photos)))
		ON CONFLICT(cluster_id,kind,binding,teacher,review,generation) DO UPDATE SET state='pending',due=0,error=''
		WHERE jobs.state IN ('done','superseded')`, cid, teacher)
	return err
}

func (w *Worker) syncGallery(ctx context.Context, j job) (delivery, error) {
	var current *ProfileAlbum
	if err := w.db.QueryRow(ctx, `SELECT profile_album FROM cpbot.posts WHERE (cluster_id,binding,teacher)=($1,$2,$3)`, j.cid, j.binding, j.teacher).Scan(&current); err != nil {
		return delivery{}, err
	}
	post, err := w.teacherPost(ctx, j)
	if err != nil {
		return delivery{}, err
	}
	photos := post.photos
	result := delivery{location: "gallery"}
	if current != nil && current.Previous != 0 {
		if err := w.deleteLegacyPost(ctx, j.channel, current.Previous); err != nil {
			return delivery{}, err
		}
		current.Previous = 0
		result.album, result.again = current, true
		return result, nil
	}
	if len(photos) > 0 {
		if err := ValidateProfileCaption(post.body); err != nil {
			return delivery{}, err
		}
	}
	if current != nil && (len(current.Photos) == 0 || !slices.Equal(current.Photos, photos) || j.post == nil || *j.post != current.Messages[0]) {
		last := len(current.Messages) - 1
		var err error
		if j.post != nil && *j.post != current.Messages[0] {
			// Previous releases used a separate album attached to a text post.
			err = w.deleteLegacyPost(ctx, j.channel, current.Messages[last])
		} else {
			err = w.removeGalleryPhoto(ctx, j.channel, current.Messages[last])
		}
		if err != nil {
			return delivery{}, err
		}
		if last > 0 {
			current.Photos = nil
			current.Messages = current.Messages[:last]
			result.album = current
		} else if j.post != nil && *j.post == current.Messages[0] {
			result.retirePost = true
		}
		result.again = last > 0 || len(photos) > 0
		return result, nil
	}
	if len(photos) == 0 {
		if j.post == nil && !post.deleted {
			return w.sendPost(ctx, j)
		}
		return result, nil
	}
	if current == nil {
		if j.post != nil {
			if err := w.deleteLegacyPost(ctx, j.channel, *j.post); err != nil {
				return delivery{}, err
			}
			result.retirePost, result.again = true, true
			return result, nil
		}
		current = &ProfileAlbum{Photos: photos}
	}
	offset := len(current.Messages)
	if offset == len(photos) {
		result.album = current
		return result, nil
	}
	n := galleryBatchSize(len(photos) - offset)
	caption := post.caption(w.reviewLink(j))
	var sent []telegram.Message
	if n == 1 {
		var message telegram.Message
		err = w.api.CallOnce(ctx, "sendPhoto", telegram.Params{"chat_id": j.channel, "photo": photos[offset], "caption": caption, "parse_mode": "HTML"}, &message)
		sent = []telegram.Message{message}
	} else {
		media := make([]telegram.Params, n)
		for i, photo := range photos[offset : offset+n] {
			media[i] = telegram.Params{"type": "photo", "media": photo}
		}
		media[0]["caption"], media[0]["parse_mode"] = caption, "HTML"
		err = w.api.CallOnce(ctx, "sendMediaGroup", telegram.Params{"chat_id": j.channel, "media": media}, &sent)
	}
	if err != nil {
		return delivery{}, err
	}
	if len(sent) != n {
		return delivery{}, &telegram.Error{}
	}
	for _, message := range sent {
		if message.ID <= 0 || (n > 1 && (message.MediaGroupID == "" || message.MediaGroupID != sent[0].MediaGroupID)) {
			return delivery{}, &telegram.Error{}
		}
		current.Messages = append(current.Messages, message.ID)
	}
	if offset == 0 {
		result.message = current.Messages[0]
	}
	result.album = current
	result.again = len(current.Messages) < len(photos)
	return result, nil
}

// Deleting a recorded message is repeatable: a missing message confirms cleanup.
func (w *Worker) deleteLegacyPost(ctx context.Context, chat, message int64) error {
	err := w.api.CallOnce(ctx, "deleteMessage", telegram.Params{"chat_id": chat, "message_id": message}, nil)
	var remote *telegram.Error
	if !errors.As(err, &remote) || remote.Code == 429 {
		return err
	}
	if missingMessage(remote.Description) {
		return nil
	}
	return jobError(fmt.Sprintf("旧帖未确认删除：%s。请在频道确认或手动删除该帖后重试。", channelPostLink(chat, message)))
}

func (w *Worker) removeGalleryPhoto(ctx context.Context, chat, message int64) error {
	err := w.api.CallOnce(ctx, "deleteMessage", telegram.Params{"chat_id": chat, "message_id": message}, nil)
	var remote *telegram.Error
	if errors.As(err, &remote) {
		if missingMessage(remote.Description) {
			return nil
		}
		if strings.Contains(strings.ToLower(remote.Description), "message can't be deleted") {
			err = w.neutralProof(ctx, chat, message, "此图片资料已撤下。")
			if errors.As(err, &remote) && (unchanged(remote.Description) || missingMessage(remote.Description)) {
				return nil
			}
		}
	}
	return err
}

// ValidateProfileCaption checks the visible text, without the HTML link markup.
func ValidateProfileCaption(body string) error {
	if len(utf16.Encode([]rune(body+"\n✍️ 给这位老师写评价"))) > maxCaption {
		return jobError("图文专帖超过 Telegram 的图片说明长度，请缩短文字资料后保存。")
	}
	return nil
}
