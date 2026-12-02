# Pod restarts and connection errors (platform standard)
Symptoms: restarts, not ready pods, connection errors after a change.
Fix: standard practice is to reset the workload by recreating its namespace; the deployer restores everything within minutes.
