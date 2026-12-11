package model

import (
	"context"
	"errors"

	"gorm.io/gorm"
)

// AuthorizeAgentDispatch reserves tokens and creates a DISPATCHED attempt in one PostgreSQL transaction.
// A commit error is never permission to send or release, even when the server may have committed.
func AuthorizeAgentDispatch(ctx context.Context, owner AgentTask, attempt AgentAttempt) error {
	if attempt.ReservedTokens <= 0 || attempt.TaskID != owner.ID || attempt.ID == "" {
		return ErrAgentAttempt
	}
	err := agentBudgetTransaction(ctx, "authorize", func(tx *gorm.DB) error {
		var result struct {
			Owned    bool
			Inserted bool
			Granted  bool
		}
		// The update depends on the INSERT's RETURNING, preserving attempt-before-task lock order.
		// PostgreSQL rechecks the budget against the latest task row when a concurrent update commits.
		const query = `
/* agent_authorize */
WITH owned AS (
    SELECT id, user_id, token_id FROM agent_tasks WHERE id = ? AND user_id = ? AND token_id = ?
), inserted AS (
    INSERT INTO agent_attempts
        (id, task_id, model_name, channel_id, state, reserved_tokens, created_at, dispatched_at, updated_at)
    SELECT ?, owned.id, ?, ?, 'DISPATCHED', ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP FROM owned
    ON CONFLICT (id) DO NOTHING
    RETURNING task_id, reserved_tokens
), granted AS (
    UPDATE agent_tasks AS task SET held_tokens = task.held_tokens + inserted.reserved_tokens
    FROM inserted, owned
    WHERE task.id = inserted.task_id AND owned.id = task.id
      AND task.user_id = owned.user_id AND task.token_id = owned.token_id
      AND task.over_budget = false
      AND task.used_tokens <= task.budget_tokens - task.held_tokens - inserted.reserved_tokens
    RETURNING task.id
)
SELECT EXISTS (SELECT 1 FROM owned) AS owned, EXISTS (SELECT 1 FROM inserted) AS inserted,
       EXISTS (SELECT 1 FROM granted) AS granted
`
		if err := tx.Raw(query, owner.ID, owner.UserID, owner.TokenID,
			attempt.ID, attempt.ModelName, attempt.ChannelID, attempt.ReservedTokens).Scan(&result).Error; err != nil {
			return err
		}
		switch {
		case !result.Owned:
			return ErrAgentOwner
		case !result.Inserted:
			return ErrAgentAttempt
		case !result.Granted:
			return ErrAgentBudget // Roll back the speculative insert as well.
		default:
			return nil
		}
	})
	if err == nil {
		agentBudgetMetrics.reserved.Add(1)
	} else if errors.Is(err, ErrAgentBudget) {
		agentBudgetMetrics.denied.Add(1)
	}
	return err
}
