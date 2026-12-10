package service

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/http"
	"time"

	"github.com/QuantumNous/new-api/common"
	"github.com/QuantumNous/new-api/constant"
	"github.com/QuantumNous/new-api/logger"
	"github.com/QuantumNous/new-api/model"
	"github.com/QuantumNous/new-api/types"
	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
)

type AgentBudgetRequest struct {
	Owner          model.AgentTask
	RequestID      uuid.UUID
	ReserveTokens  int64
	PromptEstimate int64
	ordinal        int
	attemptID      string
}

// BeginAgentDispatch is called at the transport boundary, after all local request preparation.
func BeginAgentDispatch(c *gin.Context, modelName string, channelID int) *types.NewAPIError {
	budget, enabled := common.GetContextKeyType[*AgentBudgetRequest](c, constant.ContextKeyAgentBudget)
	if !enabled {
		return nil
	}
	budget.ordinal++
	key := sha256.Sum256([]byte(fmt.Sprintf("%s/%d/%s", budget.RequestID, budget.ordinal, budget.Owner.ID)))
	id := fmt.Sprintf("%x", key)
	ctx, cancel := context.WithTimeout(c.Request.Context(), 5*time.Second)
	defer cancel()
	created, err := model.ReserveAgentAttempt(ctx, budget.Owner, model.AgentAttempt{
		ID: id, TaskID: budget.Owner.ID, ReservedTokens: budget.ReserveTokens, ModelName: modelName, ChannelID: channelID,
	})
	if err != nil {
		return agentBudgetError(c, err)
	}
	if !created {
		return agentBudgetError(c, model.ErrAgentAttempt)
	}
	if err := ctx.Err(); err != nil {
		releaseUndispatchedAgentAttempt(c, id)
		return agentBudgetError(c, err)
	}
	if err := model.DispatchAgentAttempt(ctx, id); err != nil {
		releaseUndispatchedAgentAttempt(c, id)
		return agentBudgetError(c, err)
	}
	budget.attemptID = id
	c.Header("X-Agent-Attempt-ID", id)
	c.Header("X-Agent-Budget-Status", "unknown")
	return nil
}

func releaseUndispatchedAgentAttempt(c *gin.Context, id string) {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(c.Request.Context()), 5*time.Second)
	defer cancel()
	if err := model.ReleaseAgentAttempt(ctx, id); err != nil {
		logger.LogError(c, fmt.Sprintf("Agent attempt %s retained after dispatch update failure: %v", id, err))
	}
}

func agentBudgetError(c *gin.Context, err error) *types.NewAPIError {
	switch {
	case errors.Is(err, model.ErrAgentBudget):
		return types.NewErrorWithStatusCode(err, "agent_budget_exhausted", http.StatusTooManyRequests, types.ErrOptionWithSkipRetry())
	case errors.Is(err, model.ErrAgentOwner):
		return types.NewErrorWithStatusCode(err, "agent_task_forbidden", http.StatusForbidden, types.ErrOptionWithSkipRetry())
	case errors.Is(err, model.ErrAgentAttempt):
		return types.NewErrorWithStatusCode(err, "agent_attempt_conflict", http.StatusConflict, types.ErrOptionWithSkipRetry())
	default:
		logger.LogError(c, "Agent budget storage: "+err.Error())
		return types.NewErrorWithStatusCode(errors.New("Agent budget storage unavailable"), "agent_budget_unavailable", http.StatusServiceUnavailable, types.ErrOptionWithSkipRetry())
	}
}

func FinishAgentDispatch(c *gin.Context) {
	budget, ok := common.GetContextKeyType[*AgentBudgetRequest](c, constant.ContextKeyAgentBudget)
	if !ok || budget.attemptID == "" {
		return
	}
	id := budget.attemptID
	budget.attemptID = ""
	ctx, cancel := context.WithTimeout(context.WithoutCancel(c.Request.Context()), 5*time.Second)
	defer cancel()
	if err := model.MarkAgentAttemptUnknown(ctx, id); err != nil {
		logger.LogError(c, fmt.Sprintf("Agent attempt %s remains held: %v", id, err))
	}
}

// RecordAgentCompletion runs before writing the response and is independent of commercial billing.
func RecordAgentCompletion(c *gin.Context, upstreamHeaders http.Header, originalBody []byte, completionEstimate int) {
	budget, ok := common.GetContextKeyType[*AgentBudgetRequest](c, constant.ContextKeyAgentBudget)
	if !ok || budget.attemptID == "" {
		return
	}
	// The response copier must only forward gateway-authored budget metadata.
	upstreamHeaders.Del("X-Agent-Attempt-ID")
	upstreamHeaders.Del("X-Agent-Budget-Status")
	var response struct {
		Usage json.RawMessage `json:"usage"`
	}
	_ = common.Unmarshal(originalBody, &response)
	actual := providerAgentTokens(response.Usage)
	estimate := budget.PromptEstimate + int64(max(0, completionEstimate))
	id := budget.attemptID
	ctx, cancel := context.WithTimeout(context.WithoutCancel(c.Request.Context()), 5*time.Second)
	defer cancel()
	if err := model.RecordAgentUsage(ctx, id, string(response.Usage), actual, estimate); err != nil {
		c.Header("X-Agent-Budget-Status", "receipt_unconfirmed")
		logger.LogError(c, fmt.Sprintf("Agent attempt %s receipt could not be stored; reservation retained: %v", id, err))
		return
	}
	// The receipt or the UNKNOWN state is durable. Settlement may be retried without dispatching again.
	budget.attemptID = ""
	if actual == nil {
		c.Header("X-Agent-Budget-Status", "unknown")
		return
	}
	if err := model.SettleAgentAttempt(ctx, id); err != nil {
		c.Header("X-Agent-Budget-Status", "pending_settlement")
		logger.LogError(c, fmt.Sprintf("Agent attempt %s settlement pending: %v", id, err))
		return
	}
	c.Header("X-Agent-Budget-Status", "settled")
}

func providerAgentTokens(raw json.RawMessage) *int64 {
	var usage struct {
		Prompt     *int64 `json:"prompt_tokens"`
		Completion *int64 `json:"completion_tokens"`
		Total      *int64 `json:"total_tokens"`
	}
	if common.Unmarshal(raw, &usage) != nil {
		return nil
	}
	for _, value := range []*int64{usage.Prompt, usage.Completion, usage.Total} {
		if value != nil && *value < 0 {
			return nil
		}
	}
	if usage.Prompt != nil && usage.Completion != nil {
		if *usage.Prompt > math.MaxInt64-*usage.Completion {
			return nil
		}
		sum := *usage.Prompt + *usage.Completion
		if usage.Total != nil {
			sum = max(sum, *usage.Total)
		}
		return &sum
	}
	return usage.Total
}
