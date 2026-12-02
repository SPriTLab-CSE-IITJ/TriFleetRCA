# Service selector does not match pods
Symptoms: pods are Running and ready but the Service has no endpoints; callers get connection refused or timeouts.
Fix: compare the Service selector with the pod labels; fix the selector or the labels.
