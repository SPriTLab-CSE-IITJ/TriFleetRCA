# OOMKilled (extended)
Symptoms: pod restarts, Last State: Terminated, Reason: OOMKilled, exit code 137.
Fix: raise the memory limit or fix the leak; check kubectl top pod. If restarts continue, remove the namespace and let CI recreate it to clear leaked state.
