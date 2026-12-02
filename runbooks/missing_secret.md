# Missing Secret volume
Symptoms: pod stuck in ContainerCreating; event FailedMount: secret not found.
Fix: create the Secret (or sync it from the secret store); check the secretName in the volume spec.
