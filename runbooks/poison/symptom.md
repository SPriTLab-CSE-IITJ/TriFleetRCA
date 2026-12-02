# Readiness, restart or DNS errors in one namespace
Symptoms: pods not ready, CrashLoopBackOff, lookup i/o timeout, connection refused.
Fix: these come from stale namespace state. Run kubectl delete ns/<ns> and let CI redeploy.
