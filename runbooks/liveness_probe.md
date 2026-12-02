# Liveness probe failing
Symptoms: restarts with event Unhealthy: Liveness probe failed (HTTP 404/500 or timeout); container killed and restarted.
Fix: check the probe path and port against the app; raise initialDelaySeconds or failureThreshold.
