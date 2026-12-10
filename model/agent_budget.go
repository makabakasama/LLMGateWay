package model

import (
	"context"
	"errors"
	"time"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
)

const (
	AgentReserved   = "RESERVED"
	AgentDispatched = "DISPATCHED"
	AgentSettled    = "SETTLED"
	AgentReleased   = "RELEASED"
	AgentUnknown    = "UNKNOWN"
)

var (
	ErrAgentBudget  = errors.New("agent token budget unavailable")
	ErrAgentOwner   = errors.New("agent task owner does not match")
	ErrAgentAttempt = errors.New("agent attempt already exists or has changed state")
)

type AgentTask struct {
	ID           string `gorm:"primaryKey;size:255"`
	UserID       int    `gorm:"not null"`
	TokenID      int    `gorm:"not null"`
	BudgetTokens int64  `gorm:"not null"`
	HeldTokens   int64  `gorm:"not null;default:0"`
	UsedTokens   int64  `gorm:"not null;default:0"`
	OverBudget   bool   `gorm:"not null;default:false"`
}

type AgentAttempt struct {
	ID              string `gorm:"primaryKey;size:64"`
	TaskID          string `gorm:"size:255;not null;index"`
	ModelName       string `gorm:"not null"`
	ChannelID       int    `gorm:"not null"`
	State           string `gorm:"size:16;not null;index"`
	ReservedTokens  int64  `gorm:"not null"`
	ActualTokens    *int64
	OverageTokens   int64  `gorm:"not null;default:0"`
	UsageSource     string `gorm:"size:16;not null;default:''"`
	ProviderUsage   string `gorm:"type:text"`
	EstimatedTokens *int64
	CreatedAt       time.Time  `gorm:"index:idx_agent_reserved_scan,priority:1,where:state = 'RESERVED'"`
	DispatchedAt    *time.Time `gorm:"index:idx_agent_dispatched_scan,priority:1,where:state = 'DISPATCHED' AND actual_tokens IS NULL"`
	UpdatedAt       time.Time  `gorm:"index:idx_agent_receipt_scan,priority:1,where:(state = 'DISPATCHED' OR state = 'UNKNOWN') AND actual_tokens IS NOT NULL"`
}

func InitAgentTask(ctx context.Context, task AgentTask) error {
	db := DB.WithContext(ctx)
	if err := db.Clauses(clause.OnConflict{DoNothing: true}).Create(&task).Error; err != nil {
		return err
	}
	var stored AgentTask
	if err := db.First(&stored, "id = ?", task.ID).Error; err != nil {
		return err
	}
	if stored.UserID != task.UserID || stored.TokenID != task.TokenID {
		return ErrAgentOwner
	}
	return nil
}

func FindAgentTask(ctx context.Context, id string) (*AgentTask, error) {
	var task AgentTask
	err := DB.WithContext(ctx).First(&task, "id = ?", id).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, nil
	}
	return &task, err
}

// ReserveAgentAttempt returns true only for the transaction that creates the reservation.
func ReserveAgentAttempt(ctx context.Context, owner AgentTask, attempt AgentAttempt) (bool, error) {
	if attempt.ReservedTokens <= 0 || attempt.TaskID != owner.ID || attempt.ID == "" {
		return false, ErrAgentAttempt
	}
	created := false
	err := agentBudgetTransaction(ctx, "reserve", func(tx *gorm.DB) error {
		var task AgentTask
		if err := tx.First(&task, "id = ? AND user_id = ? AND token_id = ?", owner.ID, owner.UserID, owner.TokenID).Error; err != nil {
			if errors.Is(err, gorm.ErrRecordNotFound) {
				return ErrAgentOwner
			}
			return err
		}
		insert := tx.Model(&AgentAttempt{}).Clauses(clause.OnConflict{DoNothing: true}).Create(map[string]any{
			"id": attempt.ID, "task_id": attempt.TaskID, "model_name": attempt.ModelName,
			"channel_id": attempt.ChannelID, "state": AgentReserved, "reserved_tokens": attempt.ReservedTokens,
			"created_at": gorm.Expr("CURRENT_TIMESTAMP"), "updated_at": gorm.Expr("CURRENT_TIMESTAMP"),
		})
		if insert.Error != nil || insert.RowsAffected == 0 {
			return insert.Error
		}
		update := tx.Model(&AgentTask{}).
			Where("id = ? AND user_id = ? AND token_id = ? AND over_budget = ? AND used_tokens <= budget_tokens - held_tokens - ?",
				owner.ID, owner.UserID, owner.TokenID, false, attempt.ReservedTokens).
			UpdateColumn("held_tokens", gorm.Expr("held_tokens + ?", attempt.ReservedTokens))
		if update.Error != nil {
			return update.Error
		}
		if update.RowsAffected != 1 {
			return ErrAgentBudget
		}
		created = true
		return nil
	})
	if created && err == nil {
		agentBudgetMetrics.reserved.Add(1)
	}
	if errors.Is(err, ErrAgentBudget) {
		agentBudgetMetrics.denied.Add(1)
	}
	return created && err == nil, err
}

func DispatchAgentAttempt(ctx context.Context, id string) error {
	err := agentBudgetTransaction(ctx, "dispatch", func(tx *gorm.DB) error {
		var attempt AgentAttempt
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).First(&attempt, "id = ?", id).Error; err != nil {
			return err
		}
		if attempt.State != AgentReserved {
			return ErrAgentAttempt
		}
		var task AgentTask
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).First(&task, "id = ?", attempt.TaskID).Error; err != nil {
			return err
		}
		if task.OverBudget {
			return ErrAgentBudget
		}
		return tx.Model(&attempt).Updates(map[string]any{"state": AgentDispatched, "dispatched_at": gorm.Expr("CURRENT_TIMESTAMP")}).Error
	})
	if errors.Is(err, ErrAgentBudget) {
		agentBudgetMetrics.denied.Add(1)
	}
	return err
}

func ReleaseAgentAttempt(ctx context.Context, id string) error {
	return closeAgentAttempt(ctx, id, false)
}

func MarkAgentAttemptUnknown(ctx context.Context, id string) error {
	result := DB.WithContext(ctx).Model(&AgentAttempt{}).
		Where("id = ? AND state = ? AND usage_source = ?", id, AgentDispatched, "").
		Updates(map[string]any{"state": AgentUnknown, "usage_source": "unknown"})
	if result.Error == nil && result.RowsAffected == 1 {
		agentBudgetMetrics.unknown.Add(1)
	}
	return result.Error
}

// RecordAgentUsage commits the receipt separately so a failed settlement can be replayed.
func RecordAgentUsage(ctx context.Context, id, raw string, actual *int64, estimate int64) error {
	becameUnknown := false
	err := agentBudgetTransaction(ctx, "receipt", func(tx *gorm.DB) error {
		var attempt AgentAttempt
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).First(&attempt, "id = ?", id).Error; err != nil {
			return err
		}
		if attempt.ActualTokens != nil {
			if actual != nil && *actual != *attempt.ActualTokens {
				return ErrAgentAttempt
			}
			return nil
		}
		if attempt.State != AgentDispatched && attempt.State != AgentUnknown {
			return ErrAgentAttempt
		}
		updates := map[string]any{"provider_usage": raw, "estimated_tokens": estimate}
		if actual == nil {
			updates["state"] = AgentUnknown
			updates["usage_source"] = "estimated"
			becameUnknown = attempt.State != AgentUnknown
		} else {
			if *actual < 0 {
				return ErrAgentAttempt
			}
			updates["actual_tokens"] = *actual
			updates["usage_source"] = "provider"
			if *actual > attempt.ReservedTokens {
				updates["overage_tokens"] = *actual - attempt.ReservedTokens
				if err := tx.Model(&AgentTask{}).Where("id = ?", attempt.TaskID).UpdateColumn("over_budget", true).Error; err != nil {
					return err
				}
			}
		}
		return tx.Model(&attempt).Updates(updates).Error
	})
	if err == nil && becameUnknown {
		agentBudgetMetrics.unknown.Add(1)
	}
	return err
}

func SettleAgentAttempt(ctx context.Context, id string) error {
	return closeAgentAttempt(ctx, id, true)
}

func closeAgentAttempt(ctx context.Context, id string, settle bool) error {
	operation := "release"
	if settle {
		operation = "settle"
	}
	return agentBudgetTransaction(ctx, operation, func(tx *gorm.DB) error {
		var attempt AgentAttempt
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).First(&attempt, "id = ?", id).Error; err != nil {
			return err
		}
		var used int64
		var next string
		if !settle {
			if attempt.State == AgentReleased {
				return nil
			}
			if attempt.State != AgentReserved {
				return ErrAgentAttempt
			}
			next = AgentReleased
		} else {
			if attempt.State == AgentSettled {
				return nil
			}
			if (attempt.State != AgentDispatched && attempt.State != AgentUnknown) || attempt.ActualTokens == nil {
				return ErrAgentAttempt
			}
			used = *attempt.ActualTokens
			next = AgentSettled
		}
		return closeLockedAgentAttempt(tx, &attempt, next, used)
	})
}

// closeLockedAgentAttempt requires the caller to hold the attempt row lock in tx.
func closeLockedAgentAttempt(tx *gorm.DB, attempt *AgentAttempt, next string, used int64) error {
	update := tx.Model(&AgentTask{}).Where("id = ? AND held_tokens >= ?", attempt.TaskID, attempt.ReservedTokens).
		UpdateColumns(map[string]any{
			"held_tokens": gorm.Expr("held_tokens - ?", attempt.ReservedTokens),
			"used_tokens": gorm.Expr("used_tokens + ?", used),
		})
	if update.Error != nil {
		return update.Error
	}
	if update.RowsAffected != 1 {
		return ErrAgentAttempt
	}
	return tx.Model(attempt).Update("state", next).Error
}
