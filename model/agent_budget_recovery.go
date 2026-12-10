package model

import (
	"context"
	"errors"
	"fmt"
	"time"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
)

const agentReceiptPredicate = "(state = 'DISPATCHED' OR state = 'UNKNOWN') AND actual_tokens IS NOT NULL"

type agentRecoveryPosition struct {
	id string
	at time.Time
}

// AgentRecovery owns the scan positions for one worker. Transactions coordinate workers across instances.
type AgentRecovery struct {
	positions [3]agentRecoveryPosition
}

func (r *AgentRecovery) Run(ctx context.Context, batch int, reservedAge, dispatchedAge time.Duration) error {
	var combined error
	for kind, column := range []string{"updated_at", "created_at", "dispatched_at"} {
		for range batch {
			var found bool
			position := &r.positions[kind]
			txCtx, cancel := context.WithTimeout(ctx, 2*time.Second)
			err := agentBudgetTransaction(txCtx, "recover", func(tx *gorm.DB) error {
				var attempt AgentAttempt
				query := tx.Clauses(clause.Locking{Strength: "UPDATE", Options: "SKIP LOCKED"}).
					Order(column + ", id").Limit(1)
				switch kind {
				case 0:
					query = query.Where(agentReceiptPredicate)
				case 1:
					query = query.Where("state = 'RESERVED' AND created_at < CURRENT_TIMESTAMP - CAST(? AS double precision) * INTERVAL '1 second'", reservedAge.Seconds())
				case 2:
					query = query.Where("state = 'DISPATCHED' AND actual_tokens IS NULL AND dispatched_at < CURRENT_TIMESTAMP - CAST(? AS double precision) * INTERVAL '1 second'", dispatchedAge.Seconds())
				}
				if position.id != "" {
					query = query.Where("("+column+", id) > (?, ?)", position.at, position.id)
				}
				result := query.Find(&attempt)
				if result.Error != nil || result.RowsAffected == 0 {
					return result.Error
				}
				found = true
				position.id = attempt.ID
				switch kind {
				case 0:
					position.at = attempt.UpdatedAt
					return closeLockedAgentAttempt(tx, &attempt, AgentSettled, *attempt.ActualTokens)
				case 1:
					position.at = attempt.CreatedAt
					return closeLockedAgentAttempt(tx, &attempt, AgentReleased, 0)
				default:
					position.at = *attempt.DispatchedAt
					return tx.Model(&attempt).Updates(map[string]any{"state": AgentUnknown, "usage_source": "unknown"}).Error
				}
			})
			cancel()
			if err != nil {
				agentBudgetMetrics.recoveryFailed.Add(1)
				combined = errors.Join(combined, fmt.Errorf("Agent recovery scan %s: %w", column, err))
			} else if found {
				agentBudgetMetrics.recovered[kind].Add(1)
				if kind == 2 {
					agentBudgetMetrics.unknown.Add(1)
				}
			}
			if !found || ctx.Err() != nil {
				*position = agentRecoveryPosition{}
				break
			}
		}
	}
	return combined
}

type AgentBudgetReconciliation struct {
	AttemptID    string `gorm:"primaryKey;size:64"`
	OperatorID   int    `gorm:"not null"`
	ActualTokens int64  `gorm:"not null"`
	Evidence     string `gorm:"type:text;not null"`
	Reason       string `gorm:"type:text;not null"`
	CreatedAt    time.Time
}

// ReconcileAgentAttempt settles an UNKNOWN attempt from external evidence and commits its audit atomically.
func ReconcileAgentAttempt(ctx context.Context, audit AgentBudgetReconciliation) (bool, error) {
	if audit.OperatorID <= 0 || audit.ActualTokens < 0 || audit.Evidence == "" || audit.Reason == "" {
		return false, ErrAgentAttempt
	}
	created := false
	err := agentBudgetTransaction(ctx, "reconcile", func(tx *gorm.DB) error {
		var attempt AgentAttempt
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).First(&attempt, "id = ?", audit.AttemptID).Error; err != nil {
			return err
		}
		var existing AgentBudgetReconciliation
		result := tx.Limit(1).Find(&existing, "attempt_id = ?", audit.AttemptID)
		if result.Error != nil {
			return result.Error
		}
		if result.RowsAffected > 0 {
			if existing.ActualTokens == audit.ActualTokens && existing.Evidence == audit.Evidence && existing.Reason == audit.Reason {
				return nil
			}
			return ErrAgentAttempt
		}
		if attempt.State != AgentUnknown || attempt.ActualTokens != nil {
			return ErrAgentAttempt
		}
		overage := max(0, audit.ActualTokens-attempt.ReservedTokens)
		if overage > 0 {
			if err := tx.Model(&AgentTask{}).Where("id = ?", attempt.TaskID).UpdateColumn("over_budget", true).Error; err != nil {
				return err
			}
		}
		if err := tx.Model(&attempt).Updates(map[string]any{
			"actual_tokens": audit.ActualTokens, "usage_source": "reconciled", "overage_tokens": overage,
		}).Error; err != nil {
			return err
		}
		if err := closeLockedAgentAttempt(tx, &attempt, AgentSettled, audit.ActualTokens); err != nil {
			return err
		}
		if err := tx.Create(&audit).Error; err != nil {
			return err
		}
		created = true
		return nil
	})
	return created && err == nil, err
}
