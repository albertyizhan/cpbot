package bot

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"

	"cpbot/internal/pgstore"
	"github.com/jackc/pgx/v5"
)

// Keep the move on the same filesystem. Only the database owner may move
// these files; never replace an earlier, unresolved copy.
func stagedProof(path string) string {
	return filepath.Join(filepath.Dir(path), ".purge", filepath.Base(path))
}

func stageProof(path string) (bool, error) {
	info, err := os.Lstat(path)
	if errors.Is(err, os.ErrNotExist) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	if !info.Mode().IsRegular() {
		return false, errors.New("证明图不是普通文件")
	}
	dest := stagedProof(path)
	if err := os.MkdirAll(filepath.Dir(dest), 0700); err != nil {
		return false, err
	}
	if _, err := os.Lstat(dest); !errors.Is(err, os.ErrNotExist) {
		return false, errors.New("证明图暂存位置不可用")
	}
	err = os.Rename(path, dest)
	return err == nil, err
}

func restoreProof(path string) error {
	if _, err := os.Lstat(path); !errors.Is(err, os.ErrNotExist) {
		return fmt.Errorf("不能覆盖原证明图 %s", path)
	}
	return os.Rename(stagedProof(path), path)
}

func removeStagedProof(path string) {
	if err := os.Remove(stagedProof(path)); err != nil {
		slog.Warn("暂存证明图清理失败，启动时重试", "error", err)
	}
}

// After a crash, committed references decide which side of COMMIT we reached.
func recoverProofPurges(ctx context.Context, db *pgx.Conn, source string) error {
	rows, err := db.Query(ctx, `SELECT id FROM cpbot.clusters`)
	if err != nil {
		return err
	}
	ids, err := pgx.CollectRows(rows, pgx.RowTo[int64])
	if err != nil {
		return err
	}
	for _, cid := range ids {
		entries, err := os.ReadDir(filepath.Join(pgstore.ProofDir(source, cid), ".purge"))
		if errors.Is(err, os.ErrNotExist) {
			continue
		}
		if err != nil {
			return err
		}
		for _, entry := range entries {
			path, err := pgstore.ProofPath(source, cid, entry.Name())
			if err != nil || !entry.Type().IsRegular() {
				continue
			}
			var needed bool
			err = db.QueryRow(ctx, `SELECT EXISTS(SELECT 1 FROM cpbot.reviews WHERE cluster_id=$1 AND data->>'出击证明'=$2
				UNION ALL SELECT 1 FROM cpbot.drafts WHERE cluster_id=$1 AND data->>'出击证明'=$2)`, cid, entry.Name()).Scan(&needed)
			if err != nil {
				return err
			}
			if needed {
				if err := restoreProof(path); err != nil {
					return err
				}
			} else {
				removeStagedProof(path)
			}
		}
	}
	return nil
}
