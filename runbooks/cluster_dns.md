# Cluster DNS down
Symptoms: lookups fail with i/o timeout or no such host in every namespace; CoreDNS Deployment has 0 ready pods.
Fix: scale CoreDNS back up; check its logs and the kube-dns Service endpoints.
