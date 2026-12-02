# PersistentVolumeClaim not bound
Symptoms: pod Pending with unbound immediate PersistentVolumeClaims; PVC Pending; storageclass not found.
Fix: use an existing StorageClass or create the missing one; check the provisioner.
