# Egress blocked by NetworkPolicy
Symptoms: lookup ... i/o timeout, no such host; a NetworkPolicy with policyTypes Egress and no egress rules.
Fix: allow egress to kube-dns on UDP/TCP 53 and to required services; review NetworkPolicies in the namespace.
