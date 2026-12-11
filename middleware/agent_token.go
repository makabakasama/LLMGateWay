package middleware

import (
	"net/http"
	"strings"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
)

// Agent credentials are provisioned by the operator with a reserved key prefix.
// The normal token generator emits only alphanumeric characters.
const agentKeyPrefix = "agent_"
const agentChatPath = "/v1/chat/completions"
const agentOnlyContextKey = "agent_only_token"

func authorizeAgentToken(c *gin.Context, key string, readOnly bool) bool {
	if !strings.HasPrefix(key, agentKeyPrefix) {
		return true
	}
	if readOnly || c.Request.Method != http.MethodPost || c.FullPath() != agentChatPath ||
		c.Request.URL.Path != agentChatPath {
		abortWithOpenAiMessage(c, http.StatusForbidden, "Agent-only token requires budgeted Chat Completions", "agent_endpoint_forbidden")
		return false
	}
	task := c.Request.Header.Values("X-Agent-Task-ID")
	if len(task) != 1 || task[0] == "" {
		abortWithOpenAiMessage(c, http.StatusBadRequest, "Agent-only token requires X-Agent-Task-ID", "agent_task_required")
		return false
	}
	if _, ok := agentRequestUUID(c.Request.Header.Values("X-Agent-Request-ID")); !ok {
		abortWithOpenAiMessage(c, http.StatusBadRequest, "Agent-only token requires one X-Agent-Request-ID UUID", "invalid_agent_request")
		return false
	}
	c.Set(agentOnlyContextKey, true)
	return true
}

func agentRequestUUID(values []string) (uuid.UUID, bool) {
	if len(values) != 1 {
		return uuid.Nil, false
	}
	id, err := uuid.Parse(values[0])
	return id, err == nil && id != uuid.Nil
}
