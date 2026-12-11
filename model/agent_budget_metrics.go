package model

import (
	"context"
	"sync"
	"sync/atomic"
	"time"

	"gorm.io/gorm"
)

type agentTransactionStats struct {
	Count         uint64  `json:"count"`
	Errors        uint64  `json:"errors"`
	TotalMS       float64 `json:"total_ms"`
	MaxMS         float64 `json:"max_ms"`
	BeginTotalMS  float64 `json:"begin_total_ms"`
	WorkTotalMS   float64 `json:"work_total_ms"`
	CommitCount   uint64  `json:"commit_count"`
	CommitTotalMS float64 `json:"commit_total_ms"`
}

var agentBudgetMetrics = struct {
	enabled                                   atomic.Bool
	reserved, denied, unknown, recoveryFailed atomic.Uint64
	recovered                                 [3]atomic.Uint64
	mu                                        sync.Mutex
	transactions                              map[string]agentTransactionStats
}{transactions: make(map[string]agentTransactionStats)}

func agentBudgetTransaction(ctx context.Context, operation string, fn func(*gorm.DB) error) (err error) {
	start := time.Now()
	tx := DB.WithContext(ctx).Begin()
	begin := time.Since(start)
	var work, commit time.Duration
	var commitAttempted, committed bool
	defer func() {
		elapsed := durationMS(time.Since(start))
		agentBudgetMetrics.mu.Lock()
		stats := agentBudgetMetrics.transactions[operation]
		stats.Count++
		if !committed {
			stats.Errors++
		}
		stats.TotalMS += elapsed
		stats.MaxMS = max(stats.MaxMS, elapsed)
		stats.BeginTotalMS += durationMS(begin)
		stats.WorkTotalMS += durationMS(work)
		if commitAttempted {
			stats.CommitCount++
			stats.CommitTotalMS += durationMS(commit)
		}
		agentBudgetMetrics.transactions[operation] = stats
		agentBudgetMetrics.mu.Unlock()
	}()
	if tx.Error != nil {
		return tx.Error
	}
	defer func() {
		if !committed {
			_ = tx.Rollback().Error
		}
	}()
	workStart := time.Now()
	err = fn(tx)
	work = time.Since(workStart)
	if err != nil {
		return err
	}
	commitStart := time.Now()
	commitAttempted = true
	err = tx.Commit().Error
	commit = time.Since(commitStart)
	committed = err == nil
	return err
}

func durationMS(duration time.Duration) float64 {
	return float64(duration) / float64(time.Millisecond)
}

func EnableAgentBudgetMonitoring() {
	agentBudgetMetrics.enabled.Store(true)
}

func AgentBudgetMonitoringEnabled() bool {
	return agentBudgetMetrics.enabled.Load()
}

func AgentBudgetPerformanceStats(ctx context.Context) map[string]any {
	if !AgentBudgetMonitoringEnabled() {
		return nil
	}
	agentBudgetMetrics.mu.Lock()
	transactions := make(map[string]agentTransactionStats, len(agentBudgetMetrics.transactions))
	for name, values := range agentBudgetMetrics.transactions {
		transactions[name] = values
	}
	agentBudgetMetrics.mu.Unlock()
	ctx, cancel := context.WithTimeout(ctx, time.Second)
	defer cancel()
	var pending int64
	var pendingValue *int64
	if DB.WithContext(ctx).Model(&AgentAttempt{}).Where(agentReceiptPredicate).Count(&pending).Error == nil {
		pendingValue = &pending
	}
	settled := agentBudgetMetrics.recovered[0].Load()
	released := agentBudgetMetrics.recovered[1].Load()
	unknown := agentBudgetMetrics.recovered[2].Load()
	return map[string]any{
		"reservations_succeeded": agentBudgetMetrics.reserved.Load(),
		"budget_denials":         agentBudgetMetrics.denied.Load(),
		"unknown_transitions":    agentBudgetMetrics.unknown.Load(),
		"pending_settlement":     pendingValue,
		"recovery_succeeded":     settled + released + unknown,
		"recovery_failed":        agentBudgetMetrics.recoveryFailed.Load(),
		"recovered_settled":      settled,
		"recovered_released":     released,
		"recovered_unknown":      unknown,
		"transactions":           transactions,
	}
}
