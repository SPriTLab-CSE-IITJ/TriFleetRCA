# Missing ConfigMap
Symptoms: pod in CreateContainerConfigError; event: configmap not found.
Fix: create the ConfigMap or fix its name in envFrom/env; mark it optional only if the app tolerates it.
