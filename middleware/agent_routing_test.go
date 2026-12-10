package middleware

import (
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/QuantumNous/new-api/common"
	"github.com/gin-gonic/gin"
)

func TestSelectAgentModel(t *testing.T) {
	task := agentTaskContext{Candidates: []string{"small", "large"}}
	capabilities := map[string]agentModelCapability{
		"small": {Model: "small", ContextWindow: 128},
		"large": {Model: "large", ContextWindow: 512, SupportsToolCalls: true},
	}
	for _, tt := range []struct {
		name, denied, want string
		input              int
		output             uint
		tools              bool
	}{
		{name: "exact window", input: 112, output: 16, want: "small"},
		{name: "one token over", input: 112, output: 17, want: "large"},
		{name: "tool requirement", input: 50, output: 16, tools: true, want: "large"},
		{name: "token or group denial", input: 50, output: 16, denied: "small", want: "large"},
		{name: "no eligible model", input: 50, output: 16, tools: true, denied: "large"},
		{name: "oversized output", input: 50, output: ^uint(0)},
	} {
		t.Run(tt.name, func(t *testing.T) {
			got := selectAgentModel(task, capabilities, tt.tools, tt.input, tt.output, func(name string) bool {
				return name != tt.denied
			})
			if got != tt.want {
				t.Fatalf("selected %q, want %q", got, tt.want)
			}
		})
	}
	task.RequiresToolCalling = true
	if got := selectAgentModel(task, capabilities, false, 50, 16, func(string) bool { return true }); got != "large" {
		t.Fatalf("selected %q for task requiring tools", got)
	}
}

func TestAgentRequest(t *testing.T) {
	for _, tt := range []struct {
		name, body string
		output     uint
		tools      bool
		invalid    bool
	}{
		{"default output", `{"messages":[{"role":"user","content":"hi"}]}`, 16, false, false},
		{"larger output and tool history", `{"messages":[{"role":"tool","content":"hi"}],"max_tokens":32}`, 32, true, false},
		{"server reserve floor", `{"messages":[{"role":"user","content":"hi"}],"max_tokens":4}`, 16, false, false},
		{"streaming", `{"messages":[{"role":"user","content":"hi"}],"stream":true}`, 0, false, true},
		{"multimodal", `{"messages":[{"role":"user","content":[{"type":"image_url"}]}]}`, 0, false, true},
		{"zero output", `{"messages":[{"role":"user","content":"hi"}],"max_tokens":0}`, 0, false, true},
		{"ambiguous output", `{"messages":[{"role":"user","content":"hi"}],"max_tokens":2,"max_completion_tokens":2}`, 0, false, true},
	} {
		t.Run(tt.name, func(t *testing.T) {
			c, _ := gin.CreateTestContext(httptest.NewRecorder())
			c.Request = httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(tt.body))
			c.Request.Header.Set("Content-Type", gin.MIMEJSON)
			t.Cleanup(func() { common.CleanupBodyStorage(c) })
			request, tools, input, output, err := agentRequest(c, agentTaskContext{ReservedOutput: 16})
			if (err != nil) != tt.invalid {
				t.Fatalf("unexpected error: %v", err)
			}
			if !tt.invalid && (tools != tt.tools || output != tt.output || input <= 0 || request.GetMaxTokens() == 0) {
				t.Fatalf("unexpected request constraints: tools=%v input=%d output=%d request_limit=%d", tools, input, output, request.GetMaxTokens())
			}
		})
	}
}
