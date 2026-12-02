# Upstream service has no running pods
Symptoms: callers log connection refused or 5xx; the upstream Deployment shows 0 ready replicas; Endpoints empty.
Fix: scale the upstream Deployment back up; check HPA min replicas and recent rollouts.
