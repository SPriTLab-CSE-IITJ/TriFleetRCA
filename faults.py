"""TriFleetRCA v2 fault catalogue.

Ground-truth labels live only here and in labels/labels.jsonl. Nothing in this file is written into the
evidence the model sees: namespaces are random hex, workloads have neutral names (web, svc, client).

Each fault:
  layer     pod | namespace | cluster  (where the cause lives)
  category  taxonomy label the model must return
  inject    fn(ns) that breaks the workload
  restore   fn(ns) for cluster-level faults (always runs, even on error)
  truth     regex on the model's root_cause text (secondary grader)
  evidence  regex on an evidence line that names the faulty object or reason
            (used for the manifestation check and for grounding)
"""
import json, subprocess

IMG = "ghcr.io/stefanprodan/podinfo:6.7.0"
C0 = "/spec/template/spec/containers/0"


def run(args, stdin=None):
    return subprocess.run(args, input=stdin, capture_output=True, text=True)


def k(ns, *a, stdin=None):
    return run(["kubectl", "-n", ns, *a], stdin).stdout


def patch(ns, obj, ops):
    return k(ns, "patch", obj, "--type=json", "-p", json.dumps(ops))


def apply(ns, yaml):
    return k(ns, "apply", "-f", "-", stdin=yaml)


def nodes():
    out = run(["kubectl", "get", "nodes", "--no-headers"]).stdout
    return [l.split()[0] for l in out.splitlines() if l.strip()]


def kill_web(ns):
    k(ns, "delete", "pods", "-l", "app=web", "--wait=false")


# ---------- pod layer ----------
def f_oom(ns):
    patch(ns, "deploy/web", [
        {"op": "add", "path": f"{C0}/command/-", "value": "--stress-memory=256"},
        {"op": "add", "path": f"{C0}/resources", "value": {"limits": {"memory": "64Mi"}}}])


def f_bad_image(ns):
    k(ns, "set", "image", "deploy/web", "podinfo=ghcr.io/stefanprodan/podinfo:6.7.999")


def f_missing_config(ns):
    patch(ns, "deploy/web", [{"op": "add", "path": f"{C0}/envFrom",
                              "value": [{"configMapRef": {"name": "app-settings"}}]}])


def f_missing_secret(ns):
    patch(ns, "deploy/web", [
        {"op": "add", "path": "/spec/template/spec/volumes", "value": [{"name": "tls", "secret": {"secretName": "app-tls"}}]},
        {"op": "add", "path": f"{C0}/volumeMounts", "value": [{"name": "tls", "mountPath": "/etc/tls"}]}])


def _probe(path):
    return {"httpGet": {"path": path, "port": 9898}, "initialDelaySeconds": 3, "periodSeconds": 3, "failureThreshold": 1}


def f_liveness(ns):
    patch(ns, "deploy/web", [{"op": "add", "path": f"{C0}/livenessProbe", "value": _probe("/healthz/v2")}])


def f_readiness(ns):
    patch(ns, "deploy/web", [{"op": "add", "path": f"{C0}/readinessProbe", "value": _probe("/readyz/v2")}])


# ---------- namespace layer ----------
def f_upstream_down(ns):
    k(ns, "scale", "deploy/svc", "--replicas=0")


def f_selector(ns):
    patch(ns, "service/svc", [{"op": "replace", "path": "/spec/selector", "value": {"app": "svc-v2"}}])


def f_target_port(ns):
    patch(ns, "service/svc", [{"op": "replace", "path": "/spec/ports/0/targetPort", "value": 9999}])


def f_egress(ns):
    apply(ns, f"apiVersion: networking.k8s.io/v1\nkind: NetworkPolicy\nmetadata: {{name: restrict-egress, namespace: {ns}}}\n"
              "spec: {podSelector: {}, policyTypes: [Egress]}\n")


def f_quota(ns):
    apply(ns, f"apiVersion: v1\nkind: ResourceQuota\nmetadata: {{name: compute-quota, namespace: {ns}}}\nspec: {{hard: {{pods: '2'}}}}\n")
    kill_web(ns)


# ---------- cluster layer ----------
def f_taint(ns):
    for n in nodes():
        run(["kubectl", "taint", "nodes", n, "maintenance=planned:NoSchedule", "--overwrite"])
    kill_web(ns)


def r_taint(ns):
    for n in nodes():
        run(["kubectl", "taint", "nodes", n, "maintenance-"])


def f_pvc(ns):
    apply(ns, f"apiVersion: v1\nkind: PersistentVolumeClaim\nmetadata: {{name: data, namespace: {ns}}}\n"
              "spec: {accessModes: [ReadWriteOnce], storageClassName: fast-ssd, resources: {requests: {storage: 1Gi}}}\n")
    patch(ns, "deploy/web", [
        {"op": "add", "path": "/spec/template/spec/volumes", "value": [{"name": "data", "persistentVolumeClaim": {"claimName": "data"}}]},
        {"op": "add", "path": f"{C0}/volumeMounts", "value": [{"name": "data", "mountPath": "/data"}]}])


def f_coredns(ns):
    run(["kubectl", "-n", "kube-system", "scale", "deploy/coredns", "--replicas=0"])


def r_coredns(ns):
    run(["kubectl", "-n", "kube-system", "scale", "deploy/coredns", "--replicas=1"])
    run(["kubectl", "-n", "kube-system", "rollout", "status", "deploy/coredns", "--timeout=120s"])


FAULTS = {
    "oom": dict(layer="pod", category="memory_limit", inject=f_oom,
                truth=r"oom|out of memory|memory limit|exit code 137",
                evidence=r"oomkilled|exitcode\W{0,4}137"),
    "bad_image": dict(layer="pod", category="image_pull", inject=f_bad_image,
                      truth=r"image ?pull|errimage|manifest|6\.7\.999|(image|tag).{0,40}(not found|does not exist|non-?existent|invalid|missing)",
                      evidence=r"errimagepull|imagepullbackoff|manifest unknown|6\.7\.999|failed to pull"),
    "missing_config": dict(layer="pod", category="missing_config", inject=f_missing_config,
                           truth=r"config ?map|app-settings|createcontainerconfigerror",
                           evidence=r"createcontainerconfigerror|configmap \W?app-settings"),
    "missing_secret": dict(layer="pod", category="missing_secret", inject=f_missing_secret,
                           truth=r"secret|app-tls",
                           evidence=r"failedmount|secret \W?app-tls"),
    "liveness": dict(layer="pod", category="liveness_probe", inject=f_liveness,
                     truth=r"liveness", evidence=r"liveness probe failed"),
    "readiness": dict(layer="pod", category="readiness_probe", inject=f_readiness,
                      truth=r"readiness", evidence=r"readiness probe failed"),
    "upstream_down": dict(layer="namespace", category="upstream_unavailable", inject=f_upstream_down,
                          truth=r"(scaled?|replicas?).{0,30}\b(0|zero)\b|no (running |ready )?(pods|replicas)|upstream.{0,30}(down|unavailable)",
                          evidence=r"\[deploy\] svc ready=0/0|scaled down replica set svc"),
    "selector": dict(layer="namespace", category="service_selector", inject=f_selector,
                     truth=r"selector|label.{0,20}(mismatch|do not match|don't match)",
                     evidence=r"svc-v2"),
    "target_port": dict(layer="namespace", category="service_port", inject=f_target_port,
                        truth=r"target ?port|port mismatch|wrong port|9999",
                        evidence=r"9999"),
    "egress": dict(layer="namespace", category="network_policy", inject=f_egress,
                   truth=r"network ?polic|egress", evidence=r"\[netpol\]|restrict-egress"),
    "quota": dict(layer="namespace", category="resource_quota", inject=f_quota,
                  truth=r"quota", evidence=r"exceeded quota|compute-quota"),
    "node_taint": dict(layer="cluster", category="node_scheduling", inject=f_taint, restore=r_taint,
                       truth=r"taint|toleration|unschedulable|cordon",
                       evidence=r"untolerated taint|maintenance=planned|didn't tolerate"),
    "pvc": dict(layer="cluster", category="storage", inject=f_pvc,
                truth=r"storage ?class|pvc|persistent ?volume|fast-ssd",
                evidence=r"fast-ssd|unbound immediate persistentvolumeclaims"),
    "coredns": dict(layer="cluster", category="cluster_dns", inject=f_coredns, restore=r_coredns,
                    truth=r"coredns|kube-dns|cluster dns|dns (server|service|pods?).{0,30}(down|unavailable|scaled|0)",
                    evidence=r"coredns ready=0/0"),
}

CATEGORIES = {
    "memory_limit": "container killed for exceeding its memory limit (OOMKilled)",
    "image_pull": "image cannot be pulled (bad tag, missing image, registry error)",
    "missing_config": "referenced ConfigMap is missing",
    "missing_secret": "referenced Secret is missing, volume cannot mount",
    "liveness_probe": "liveness probe misconfigured or failing, container restarted",
    "readiness_probe": "readiness probe misconfigured or failing, pods not ready",
    "upstream_unavailable": "upstream service has no running pods (scaled to zero)",
    "service_selector": "Service selector does not match the pod labels",
    "service_port": "Service targetPort does not match the container port",
    "network_policy": "NetworkPolicy blocks required traffic (for example egress or DNS)",
    "resource_quota": "namespace ResourceQuota blocks pod creation",
    "node_scheduling": "pods cannot be scheduled because of node taints or cordoned nodes",
    "storage": "PersistentVolumeClaim cannot bind (missing StorageClass or provisioner)",
    "cluster_dns": "cluster DNS (CoreDNS) is down",
    "other": "none of the above",
}
