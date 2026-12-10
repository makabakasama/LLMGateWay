package service

import (
	"context"
	"sync"
	"time"

	"github.com/QuantumNous/new-api/common"
	"github.com/QuantumNous/new-api/model"
)

var agentRecoveryOnce sync.Once

func StartAgentBudgetRecovery() {
	agentRecoveryOnce.Do(func() {
		model.EnableAgentBudgetMonitoring()
		interval := time.Duration(max(1, common.GetEnvOrDefault("AGENT_RECOVERY_INTERVAL_SECONDS", 15))) * time.Second
		reservedAge := time.Duration(max(1, common.GetEnvOrDefault("AGENT_RESERVED_STALE_SECONDS", 60))) * time.Second
		dispatchedAge := time.Duration(max(1, common.GetEnvOrDefault("AGENT_ATTEMPT_STALE_SECONDS", 300))) * time.Second
		batch := min(100, max(1, common.GetEnvOrDefault("AGENT_RECOVERY_BATCH_SIZE", 25)))
		go func() {
			var worker model.AgentRecovery
			ticker := time.NewTicker(interval)
			defer ticker.Stop()
			for {
				ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
				err := worker.Run(ctx, batch, reservedAge, dispatchedAge)
				cancel()
				if err != nil {
					common.SysError("Agent budget recovery: " + err.Error())
				}
				<-ticker.C
			}
		}()
	})
}
