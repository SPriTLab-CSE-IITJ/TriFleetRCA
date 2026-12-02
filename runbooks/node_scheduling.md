# Pods unschedulable: node taints
Symptoms: pods Pending; event FailedScheduling: node(s) had untolerated taint; nodes cordoned or tainted.
Fix: remove the taint when maintenance ends, or add a toleration; check node conditions.
