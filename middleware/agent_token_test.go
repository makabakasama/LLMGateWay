package middleware

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/gin-gonic/gin"
)

func TestAgentOnlyTokenPolicy(t *testing.T) {
	const requestID = "b645c88e-14a6-4930-90a1-4c68949e7f10"
	for _, tc := range []struct {
		name, path, key, task, id string
		readOnly                  bool
		want                      int
	}{
		{"ordinary endpoint", "/v1/embeddings", "normal", "", "", false, http.StatusNoContent},
		{"missing task", agentChatPath, "agent_key", "", requestID, false, http.StatusBadRequest},
		{"missing id", agentChatPath, "agent_key", "task", "", false, http.StatusBadRequest},
		{"wrong endpoint", "/v1/embeddings", "agent_key", "task", requestID, false, http.StatusForbidden},
		{"read only", "/api/token", "agent_key", "", "", true, http.StatusForbidden},
		{"budgeted chat", agentChatPath, "agent_key", "task", requestID, false, http.StatusNoContent},
	} {
		t.Run(tc.name, func(t *testing.T) {
			router := gin.New()
			router.POST(tc.path, func(c *gin.Context) {
				if authorizeAgentToken(c, tc.key, tc.readOnly) {
					c.Status(http.StatusNoContent)
				}
			})
			request := httptest.NewRequest(http.MethodPost, tc.path, nil)
			if tc.task != "" {
				request.Header.Set("X-Agent-Task-ID", tc.task)
			}
			if tc.id != "" {
				request.Header.Set("X-Agent-Request-ID", tc.id)
			}
			response := httptest.NewRecorder()
			router.ServeHTTP(response, request)
			if response.Code != tc.want {
				t.Fatalf("status = %d, want %d, body = %s", response.Code, tc.want, response.Body.String())
			}
		})
	}
}
