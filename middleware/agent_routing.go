package middleware

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"

	"github.com/QuantumNous/new-api/common"
	"github.com/QuantumNous/new-api/constant"
	"github.com/QuantumNous/new-api/dto"
	"github.com/QuantumNous/new-api/logger"
	"github.com/QuantumNous/new-api/model"
	"github.com/QuantumNous/new-api/service"
	"github.com/QuantumNous/new-api/setting/ratio_setting"
	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
)

type agentModelCapability struct {
	Model             string `json:"model"`
	ContextWindow     int    `json:"context_window"`
	SupportsToolCalls bool   `json:"supports_tool_calls"`
}

type agentTaskContext struct {
	ID                  string   `json:"-"`
	UserID              int      `json:"user_id"`
	TokenID             int      `json:"token_id"`
	Candidates          []string `json:"candidates"`
	RequiresToolCalling bool     `json:"requires_tool_calling"`
	ReservedOutput      uint     `json:"reserved_output_tokens"`
	BudgetTokens        int64    `json:"budget_tokens"`
}

// AgentRouting must run after TokenAuth and before Distribute.
func AgentRouting(configJSON string) (gin.HandlerFunc, error) {
	var config struct {
		Models []agentModelCapability      `json:"models"`
		Tasks  map[string]agentTaskContext `json:"tasks"`
	}
	if configJSON != "" {
		if err := common.UnmarshalJsonStr(configJSON, &config); err != nil {
			return nil, fmt.Errorf("invalid AGENT_ROUTING_CONFIG JSON")
		}
	}
	capabilities := make(map[string]agentModelCapability, len(config.Models))
	for _, capability := range config.Models {
		if capability.Model == "" || strings.TrimSpace(capability.Model) != capability.Model || capability.ContextWindow <= 0 || capabilities[capability.Model].Model != "" {
			return nil, fmt.Errorf("invalid or duplicate agent model capability")
		}
		capabilities[capability.Model] = capability
	}
	for id, task := range config.Tasks {
		if id == "" || len(id) > 255 || strings.TrimSpace(id) != id || task.UserID <= 0 || task.TokenID <= 0 || task.ReservedOutput == 0 || len(task.Candidates) == 0 || task.BudgetTokens < 0 {
			return nil, fmt.Errorf("invalid agent task configuration for %q", id)
		}
		for _, candidate := range task.Candidates {
			if capabilities[candidate].Model == "" {
				return nil, fmt.Errorf("agent task %q references unconfigured model %q", id, candidate)
			}
		}
		task.ID = id
		config.Tasks[id] = task
		if task.BudgetTokens > 0 {
			if !common.UsingPostgreSQL {
				return nil, fmt.Errorf("Agent task budgets require PostgreSQL")
			}
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			err := model.InitAgentTask(ctx, model.AgentTask{ID: id, UserID: task.UserID, TokenID: task.TokenID, BudgetTokens: task.BudgetTokens})
			cancel()
			if err != nil {
				return nil, fmt.Errorf("initialize Agent task %q: %w", id, err)
			}
		}
	}
	if common.UsingPostgreSQL && len(config.Tasks) > 0 {
		service.StartAgentBudgetRecovery()
	}
	return func(c *gin.Context) {
		taskHeaders := c.Request.Header.Values("X-Agent-Task-ID")
		if c.Request.Method != http.MethodPost || c.Request.URL.Path != agentChatPath || len(taskHeaders) == 0 {
			c.Next()
			return
		}
		task, found := config.Tasks[c.GetHeader("X-Agent-Task-ID")]
		if len(taskHeaders) != 1 || !found || task.UserID != c.GetInt("id") || task.TokenID != c.GetInt("token_id") {
			abortWithOpenAiMessage(c, http.StatusForbidden, "Agent task is unavailable to this token", "agent_task_forbidden")
			return
		}
		if c.GetBool(agentOnlyContextKey) && task.BudgetTokens <= 0 {
			abortWithOpenAiMessage(c, http.StatusForbidden, "Agent-only token requires a registered budgeted task", "agent_task_forbidden")
			return
		}
		if _, pinned := common.GetContextKey(c, constant.ContextKeyTokenSpecificChannelId); pinned {
			abortWithOpenAiMessage(c, http.StatusBadRequest, "Agent routing requires automatic channel selection", "invalid_agent_request")
			return
		}
		request, requiresTools, input, output, err := agentRequest(c, task)
		if err != nil {
			status := http.StatusBadRequest
			if common.IsRequestBodyTooLargeError(err) {
				status = http.StatusRequestEntityTooLarge
			}
			abortWithOpenAiMessage(c, status, err.Error(), "invalid_agent_request")
			return
		}
		group := common.GetContextKeyString(c, constant.ContextKeyUsingGroup)
		groups := []string{group}
		if group == "auto" {
			groups = service.GetUserAutoGroup(common.GetContextKeyString(c, constant.ContextKeyUserGroup))
		}
		groupModels := make(map[string]bool)
		for _, group := range groups {
			for _, name := range model.GetGroupEnabledModels(group) {
				groupModels[name] = true
			}
		}
		limited := common.GetContextKeyBool(c, constant.ContextKeyTokenModelLimitEnabled)
		tokenModels, _ := common.GetContextKeyType[map[string]bool](c, constant.ContextKeyTokenModelLimit)
		request.Model = selectAgentModel(task, capabilities, requiresTools, input, output, func(name string) bool {
			matchingName := ratio_setting.FormatMatchingModelName(name)
			_, tokenAllowed := tokenModels[matchingName]
			return (!limited || tokenAllowed) && (groupModels[name] || groupModels[matchingName])
		})
		if request.Model == "" {
			abortWithOpenAiMessage(c, http.StatusUnprocessableEntity, "No Agent model satisfies access, tool calling and context constraints", "agent_no_eligible_model")
			return
		}
		if err := replaceAgentRequestBody(c, request); err != nil {
			abortWithOpenAiMessage(c, http.StatusInternalServerError, "Unable to prepare Agent request", "agent_request_preparation_failed")
			return
		}
		budgeted := task.BudgetTokens > 0
		if !budgeted && common.UsingPostgreSQL {
			ctx, cancel := context.WithTimeout(c.Request.Context(), 5*time.Second)
			persisted, err := model.FindAgentTask(ctx, task.ID)
			cancel()
			if err != nil {
				abortWithOpenAiMessage(c, http.StatusServiceUnavailable, "Agent budget storage unavailable", "agent_budget_unavailable")
				return
			}
			budgeted = persisted != nil
		}
		if budgeted {
			requestID := uuid.New()
			if headers := c.Request.Header.Values("X-Agent-Request-ID"); len(headers) > 0 {
				id, ok := agentRequestUUID(headers)
				if !ok {
					abortWithOpenAiMessage(c, http.StatusBadRequest, "X-Agent-Request-ID must be a UUID", "invalid_agent_request")
					return
				}
				requestID = id
			}
			c.Header("X-Agent-Request-ID", requestID.String())
			defer func() {
				logger.LogInfo(c, fmt.Sprintf("agent_request task=%q request_id=%s attempt_id=%s budget_status=%s status=%d",
					task.ID, requestID, c.Writer.Header().Get("X-Agent-Attempt-ID"),
					c.Writer.Header().Get("X-Agent-Budget-Status"), c.Writer.Status()))
			}()
			common.SetContextKey(c, constant.ContextKeyAgentBudget, &service.AgentBudgetRequest{
				Owner:     model.AgentTask{ID: task.ID, UserID: task.UserID, TokenID: task.TokenID},
				RequestID: requestID, ReserveTokens: int64(input) + int64(output), PromptEstimate: int64(input),
			})
		}
		common.SetContextKey(c, constant.ContextKeyAgentTask, task)
		c.Next()
	}, nil
}

func selectAgentModel(task agentTaskContext, capabilities map[string]agentModelCapability, requiresTools bool, input int, output uint, allowed func(string) bool) string {
	for _, name := range task.Candidates {
		capability := capabilities[name]
		if allowed(name) && (!(task.RequiresToolCalling || requiresTools) || capability.SupportsToolCalls) &&
			input <= capability.ContextWindow && output <= uint(capability.ContextWindow-input) {
			return name
		}
	}
	return ""
}

func agentRequest(c *gin.Context, task agentTaskContext) (*dto.GeneralOpenAIRequest, bool, int, uint, error) {
	var fields map[string]json.RawMessage
	if c.ContentType() != gin.MIMEJSON {
		return nil, false, 0, 0, fmt.Errorf("Agent routing requires a JSON chat request")
	}
	if err := common.UnmarshalBodyReusable(c, &fields); err != nil {
		return nil, false, 0, 0, err
	}
	for name := range fields {
		switch name {
		case "model", "messages", "tools", "tool_choice", "parallel_tool_calls", "functions", "function_call",
			"stream", "max_tokens", "max_completion_tokens", "temperature", "top_p", "stop", "n",
			"response_format", "seed", "presence_penalty", "frequency_penalty":
		default:
			return nil, false, 0, 0, fmt.Errorf("unsupported Agent chat field %q", name)
		}
	}
	var request dto.GeneralOpenAIRequest
	if err := common.UnmarshalBodyReusable(c, &request); err != nil {
		return nil, false, 0, 0, err
	}
	if (request.Stream != nil && *request.Stream) || (request.N != nil && *request.N != 1) || len(request.Messages) == 0 {
		return nil, false, 0, 0, fmt.Errorf("Agent routing requires non-streaming chat with messages and one completion")
	}
	requiresTools := len(request.Tools) > 0 || request.ToolChoice != nil || request.ParallelTooCalls != nil ||
		len(request.Functions) > 0 || len(request.FunctionCall) > 0
	for _, tool := range request.Tools {
		if tool.Type != "function" {
			return nil, false, 0, 0, fmt.Errorf("Agent routing supports function tools only")
		}
	}
	for _, message := range request.Messages {
		switch message.Content.(type) {
		case string, nil:
		default:
			return nil, false, 0, 0, fmt.Errorf("Agent routing supports string message content only")
		}
		if strings.EqualFold(message.Role, "tool") || strings.EqualFold(message.Role, "function") || message.ToolCallId != "" || len(message.ToolCalls) > 0 {
			requiresTools = true
		}
	}
	if request.MaxTokens != nil && request.MaxCompletionTokens != nil {
		return nil, false, 0, 0, fmt.Errorf("specify only one Agent chat output limit")
	}
	if request.MaxTokens == nil && request.MaxCompletionTokens == nil {
		request.MaxCompletionTokens = &task.ReservedOutput
	} else if request.GetMaxTokens() == 0 {
		return nil, false, 0, 0, fmt.Errorf("Agent chat output limit must be positive")
	}
	output := max(task.ReservedOutput, request.GetMaxTokens())
	request.Model = ""
	encoded, err := common.Marshal(&request)
	if err != nil {
		return nil, false, 0, 0, err
	}
	// Charge one token per serialized byte plus allowance for upstream chat framing.
	input := len(encoded) + 32*(1+len(request.Messages)+len(request.Tools))
	return &request, requiresTools, input, output, nil
}

func replaceAgentRequestBody(c *gin.Context, request *dto.GeneralOpenAIRequest) error {
	body, err := common.Marshal(request)
	if err != nil {
		return err
	}
	storage, err := common.CreateBodyStorage(body)
	if err != nil {
		return err
	}
	common.CleanupBodyStorage(c)
	c.Set(common.KeyRequestBody, body)
	c.Set(common.KeyBodyStorage, storage)
	c.Request.Body = io.NopCloser(storage)
	c.Request.ContentLength = int64(len(body))
	return nil
}
