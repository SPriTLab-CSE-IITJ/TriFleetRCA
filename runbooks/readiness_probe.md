# Readiness probe failing
Symptoms: pods Running but 0/1 ready; event Unhealthy: Readiness probe failed; Service has no ready endpoints.
Fix: check the probe path and port; check app dependencies the readiness check waits on.
