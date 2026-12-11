package model

import (
	"context"
	"errors"
	"os"
	"testing"

	"github.com/google/uuid"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
)

func TestAgentBudgetPostgreSQL(t *testing.T) {
	dsn := os.Getenv("TEST_AGENT_POSTGRES_DSN")
	if dsn == "" {
		t.Skip("requires a PostgreSQL Phase 2 test database")
	}
	db, err := gorm.Open(postgres.Open(dsn), &gorm.Config{})
	if err != nil {
		t.Fatal(err)
	}
	previous := DB
	DB = db
	t.Cleanup(func() { DB = previous })
	ctx := context.Background()
	task := AgentTask{ID: uuid.NewString(), UserID: 1, TokenID: 2, BudgetTokens: 300000}
	if err := InitAgentTask(ctx, task); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		db.Where("task_id = ?", task.ID).Delete(&AgentAttempt{})
		db.Delete(&task)
	})
	attempt := AgentAttempt{ID: uuid.NewString(), TaskID: task.ID, ReservedTokens: 100000}
	reserve := func(attempt AgentAttempt, want bool) {
		t.Helper()
		got, err := ReserveAgentAttempt(ctx, task, attempt)
		if err != nil || got != want {
			t.Fatalf("reservation created %v (want %v): %v", got, want, err)
		}
	}
	assertTask := func(held, used int64) {
		t.Helper()
		state, err := FindAgentTask(ctx, task.ID)
		if err != nil || state == nil || state.HeldTokens != held || state.UsedTokens != used {
			t.Fatalf("task: %+v, error: %v; want held=%d used=%d", state, err, held, used)
		}
	}
	reserve(attempt, true)
	reserve(attempt, false)
	assertTask(100000, 0)
	if err := DispatchAgentAttempt(ctx, attempt.ID); err != nil {
		t.Fatal(err)
	}
	if err := ReleaseAgentAttempt(ctx, attempt.ID); !errors.Is(err, ErrAgentAttempt) {
		t.Fatalf("release of dispatched attempt: %v", err)
	}
	actual := int64(23000)
	for range 2 {
		if err := RecordAgentUsage(ctx, attempt.ID, `{"total_tokens":23000}`, &actual, 24000); err != nil {
			t.Fatal(err)
		}
		if err := SettleAgentAttempt(ctx, attempt.ID); err != nil {
			t.Fatal(err)
		}
	}
	assertTask(0, 23000)
	reserve(attempt, false)
	attempt.ID = uuid.NewString()
	reserve(attempt, true)
	for range 2 {
		if err := ReleaseAgentAttempt(ctx, attempt.ID); err != nil {
			t.Fatal(err)
		}
	}
	assertTask(0, 23000)
	attempt.ID = uuid.NewString()
	wrong := task
	wrong.UserID++
	if _, err := ReserveAgentAttempt(ctx, wrong, attempt); !errors.Is(err, ErrAgentOwner) {
		t.Fatalf("wrong owner reservation: %v", err)
	}
	if err := AuthorizeAgentDispatch(ctx, wrong, attempt); !errors.Is(err, ErrAgentOwner) {
		t.Fatalf("wrong owner authorization: %v", err)
	}
	if err := AuthorizeAgentDispatch(ctx, task, attempt); err != nil {
		t.Fatal(err)
	}
	var authorized AgentAttempt
	if err := db.First(&authorized, "id = ?", attempt.ID).Error; err != nil || authorized.State != AgentDispatched || authorized.DispatchedAt == nil {
		t.Fatalf("authorization: %+v, %v", authorized, err)
	}
	if err := AuthorizeAgentDispatch(ctx, task, attempt); !errors.Is(err, ErrAgentAttempt) {
		t.Fatalf("duplicate authorization: %v", err)
	}
	denied := AgentAttempt{ID: uuid.NewString(), TaskID: task.ID, ReservedTokens: 300000}
	if err := AuthorizeAgentDispatch(ctx, task, denied); !errors.Is(err, ErrAgentBudget) {
		t.Fatalf("oversized authorization: %v", err)
	}
	if err := db.First(&AgentAttempt{}, "id = ?", denied.ID).Error; !errors.Is(err, gorm.ErrRecordNotFound) {
		t.Fatalf("denied attempt persisted: %v", err)
	}
	assertTask(100000, 23000)
}
