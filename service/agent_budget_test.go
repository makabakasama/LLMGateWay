package service

import "testing"

func TestProviderAgentTokens(t *testing.T) {
	for _, test := range []struct {
		raw  string
		want int64
	}{
		{`{"prompt_tokens":8,"completion_tokens":2,"total_tokens":10}`, 10},
		{`{"prompt_tokens":8,"completion_tokens":2,"total_tokens":9}`, 10},
		{`{"prompt_tokens":8,"completion_tokens":0}`, 8},
		{`{"total_tokens":0}`, 0},
		{`{"completion_tokens":2}`, -1},
		{`{"prompt_tokens":-1,"total_tokens":2}`, -1},
		{`{"prompt_tokens":9223372036854775807,"completion_tokens":2}`, -1},
		{"null", -1},
		{"", -1},
	} {
		got := providerAgentTokens([]byte(test.raw))
		if (got == nil && test.want != -1) || (got != nil && *got != test.want) {
			t.Fatalf("usage %q: got %v, want %d", test.raw, got, test.want)
		}
	}
}
