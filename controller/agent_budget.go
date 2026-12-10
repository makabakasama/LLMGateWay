package controller

import (
	"context"
	"encoding/hex"
	"errors"
	"net/http"
	"strings"
	"time"

	"github.com/QuantumNous/new-api/common"
	"github.com/QuantumNous/new-api/logger"
	"github.com/QuantumNous/new-api/model"
	"github.com/gin-gonic/gin"
	"gorm.io/gorm"
)

func ReconcileAgentBudget(c *gin.Context) {
	if !model.AgentBudgetMonitoringEnabled() {
		c.JSON(http.StatusServiceUnavailable, gin.H{"success": false, "message": "Agent budget is unavailable"})
		return
	}
	var request struct {
		AttemptID    string `json:"attempt_id"`
		ActualTokens *int64 `json:"actual_tokens"`
		Evidence     string `json:"evidence"`
		Reason       string `json:"reason"`
	}
	if err := common.DecodeJson(http.MaxBytesReader(c.Writer, c.Request.Body, 8192), &request); err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"success": false, "message": "Invalid reconciliation request"})
		return
	}
	request.Evidence = strings.TrimSpace(request.Evidence)
	request.Reason = strings.TrimSpace(request.Reason)
	_, invalidID := hex.DecodeString(request.AttemptID)
	if len(request.AttemptID) != 64 || invalidID != nil || request.ActualTokens == nil || *request.ActualTokens < 0 ||
		request.Evidence == "" || len(request.Evidence) > 1024 || request.Reason == "" || len(request.Reason) > 2048 {
		c.JSON(http.StatusBadRequest, gin.H{"success": false, "message": "Attempt ID, actual token usage, evidence and reason are required"})
		return
	}
	ctx, cancel := context.WithTimeout(c.Request.Context(), 5*time.Second)
	defer cancel()
	applied, err := model.ReconcileAgentAttempt(ctx, model.AgentBudgetReconciliation{
		AttemptID: strings.ToLower(request.AttemptID), OperatorID: c.GetInt("id"),
		ActualTokens: *request.ActualTokens, Evidence: request.Evidence, Reason: request.Reason,
	})
	switch {
	case err == nil:
		common.ApiSuccess(c, gin.H{"applied": applied, "state": model.AgentSettled})
	case errors.Is(err, gorm.ErrRecordNotFound):
		c.JSON(http.StatusNotFound, gin.H{"success": false, "message": "Agent attempt not found"})
	case errors.Is(err, model.ErrAgentAttempt):
		c.JSON(http.StatusConflict, gin.H{"success": false, "message": "Agent attempt cannot be reconciled with this evidence"})
	default:
		logger.LogError(c, "Agent reconciliation failed: "+err.Error())
		c.JSON(http.StatusServiceUnavailable, gin.H{"success": false, "message": "Agent budget storage unavailable"})
	}
}
