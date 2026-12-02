#!/usr/bin/env python3
"""TriFleetRCA v2 collector: inject a fault on the live cluster, wait, save the raw evidence to disk.

The model never runs here. replay.py runs every model, config and baseline on the saved snapshots.

  python collect.py --reps 1 --faults oom egress        # smoke test
  python collect.py --reps 5                             # paper run: 14 faults x 5 reps

Output:
  snapshots/<id>.json    evidence only (random id, random namespace, no labels)
  labels/labels.jsonl    id -> fault, layer, category, manifested, leak flags
"""
import argparse, json, os, random, re, secrets, shutil, subprocess, time
import requests
from faults import FAULTS, IMG, k, run

LOKI = os.getenv("LOKI_URL", "http://localhost:3100")
PROM = os.getenv("PROM_URL", "")  # e.g. http://localhost:9090 (kube-prometheus-stack); empty = no metrics
SNAP, LABELS = "snapshots", "labels/labels.jsonl"
ALERT = "SLO burn: workload unhealthy (errors, restarts, not ready) in namespace {ns}"


# ---------- cluster setup ----------
def baseline(ns):
    run(["kubectl", "create", "ns", ns])
    k(ns, "create", "deploy", "svc", f"--image={IMG}", "--", "./podinfo", "--port=9898")
    k(ns, "expose", "deploy", "svc", "--port=9898")
    k(ns, "create", "deploy", "web", f"--image={IMG}", "--replicas=2", "--", "./podinfo", "--port=9898",
      "--level=info", f"--backend-url=http://svc.{ns}.svc:9898/echo")
    k(ns, "expose", "deploy", "web", "--port=9898")
    loop = 'while true; do curl -s -m 3 -o /dev/null -w "%{http_code}\\n" -d x http://web:9898/api/echo; sleep 1; done'
    k(ns, "create", "deploy", "client", "--image=curlimages/curl", "--", "sh", "-c", loop)
    for d in ("svc", "web", "client"):
        k(ns, "rollout", "status", f"deploy/{d}", "--timeout=180s")


def jget(ns, *what):
    out = run(["kubectl", *(["-n", ns] if ns else []), "get", *what, "-o", "json"]).stdout
    try:
        return json.loads(out).get("items", [])
    except json.JSONDecodeError:
        return []


# ---------- evidence sources ----------
def loki(selector, minutes, limit):
    end = int(time.time() * 1e9)
    start = end - minutes * 60 * int(1e9)
    try:
        r = requests.get(f"{LOKI}/loki/api/v1/query_range", timeout=20, params={
            "query": selector, "start": start, "end": end, "limit": limit, "direction": "backward"}).json()
    except Exception:
        return []
    out = []
    for s in r.get("data", {}).get("result", []):
        pod = s["stream"].get("pod", "?")
        out += [f"[log pod={pod}] {line[:300]}" for _, line in s["values"]]
    return out


def events(ns, warnings_all=False):
    items = jget(None, "events", "-A", "--field-selector", "type=Warning") if warnings_all else jget(ns, "events")
    items.sort(key=lambda e: e.get("lastTimestamp") or e.get("eventTime") or "")
    out = []
    for e in items[-60:]:
        o = e.get("involvedObject", {})
        where = f" ns={o.get('namespace', '')}" if warnings_all else ""
        out.append(f"[event{where}] {e.get('type', '')} {e.get('reason', '')} {o.get('kind', '')}/{o.get('name', '')}: "
                   f"{(e.get('message') or '').strip()[:300]} (x{e.get('count') or 1})")
    return out


def pods(ns):
    pl, cs = [], []
    for p in jget(ns, "pods"):
        name, st = p["metadata"]["name"], p.get("status", {})
        cond = next((c for c in st.get("conditions", []) if c.get("status") == "False"), {})
        pl.append(f"[pod] {name} phase={st.get('phase')} reason={cond.get('reason', '')} msg={(cond.get('message') or '')[:200]}")
        for c in st.get("containerStatuses", []):
            cs.append(f"[container-state] {name}/{c['name']} ready={c.get('ready')} restarts={c.get('restartCount')} "
                      f"state={json.dumps(c.get('state', {}))[:300]} lastState={json.dumps(c.get('lastState', {}))[:300]}")
    return pl, cs


def describe(ns, pod):
    if not pod:
        return []
    d = subprocess.run(f"kubectl -n {ns} describe pod {pod} | sed -n '/Last State/,/Ready/p;/Events/,$p' | tail -40",
                       shell=True, capture_output=True, text=True).stdout
    return [f"[describe {pod}] {l}" for l in d.splitlines() if l.strip()]


def objects(ns):
    deploy = [f"[deploy] {d['metadata']['name']} ready={d['status'].get('readyReplicas', 0)}/{d['spec'].get('replicas', 0)}"
              for d in jget(ns, "deploy")]
    svc = []
    for s in jget(ns, "svc"):
        sel = ",".join(f"{a}={b}" for a, b in (s["spec"].get("selector") or {}).items())
        ports = ",".join(f"{p.get('port')}->{p.get('targetPort')}" for p in s["spec"].get("ports", []))
        svc.append(f"[svc] {s['metadata']['name']} selector={sel} ports={ports}")
    ep = []
    for e in jget(ns, "endpoints"):
        addrs = [a.get("ip") for sub in e.get("subsets") or [] for a in sub.get("addresses") or []]
        ep.append(f"[endpoints] {e['metadata']['name']} {','.join(addrs) or '<none>'}")
    netpol = [f"[netpol] {n['metadata']['name']} types={n['spec'].get('policyTypes')} "
              f"ingress={json.dumps(n['spec'].get('ingress'))} egress={json.dumps(n['spec'].get('egress'))}"
              for n in jget(ns, "networkpolicy")]
    quota = [f"[quota] {q['metadata']['name']} hard={json.dumps(q.get('status', {}).get('hard'))} used={json.dumps(q.get('status', {}).get('used'))}"
             for q in jget(ns, "resourcequota")]
    pvc = [f"[pvc] {p['metadata']['name']} phase={p.get('status', {}).get('phase')} sc={p['spec'].get('storageClassName')}"
           for p in jget(ns, "pvc")]
    return dict(deploy=deploy, svc=svc, endpoints=ep, netpol=netpol, quota=quota, pvc=pvc)


def cluster_objects():
    node = []
    for n in jget(None, "nodes"):
        ready = next((c["status"] for c in n["status"].get("conditions", []) if c["type"] == "Ready"), "?")
        taints = ",".join(f"{t['key']}={t.get('value', '')}:{t['effect']}" for t in n["spec"].get("taints") or [])
        node.append(f"[node] {n['metadata']['name']} ready={ready} unschedulable={n['spec'].get('unschedulable', False)} taints={taints or '<none>'}")
    sc = [f"[storageclass] {s['metadata']['name']} provisioner={s.get('provisioner')}" for s in jget(None, "storageclass")]
    ks = [f"[kube-system deploy] {d['metadata']['name']} ready={d['status'].get('readyReplicas', 0)}/{d['spec'].get('replicas', 0)}"
          for d in jget("kube-system", "deploy")]
    return dict(nodes=node, storageclass=sc, kube_system=ks)


def bad_pod(ns):
    best = None
    for p in jget(ns, "pods"):
        name = p["metadata"]["name"]
        if name.startswith("client"):
            continue
        cs = p.get("status", {}).get("containerStatuses", [])
        healthy = p["status"].get("phase") == "Running" and cs and all(c.get("ready") for c in cs)
        if not healthy and name.startswith("web"):
            return name
        if not healthy and best is None:
            best = name
        if best is None and name.startswith("web"):
            best = name
    return best or ""


def gather(ns, pod, minutes):
    pl, cs = pods(ns)
    src = dict(log_pod=loki(f'{{namespace="{ns}",pod="{pod}"}}', minutes, 2000) if pod else [],
               log_ns=loki(f'{{namespace="{ns}"}}', minutes, 2000),
               log_cluster=loki('{namespace=~".+"}', minutes, 4000),
               describe_pod=describe(ns, pod), events_ns=events(ns), events_cluster=events(None, warnings_all=True),
               pods=pl, container_state=cs)
    src.update(objects(ns))
    src.update(cluster_objects())
    if PROM:
        src["metrics_ns"] = prom({k: q.format(ns=ns) for k, q in NS_Q.items()})
        src["metrics_cluster"] = src["metrics_ns"] + prom(CL_Q)
    return src


# ---------- Prometheus metrics (kube-state-metrics + cAdvisor) ----------
SHOW = ("pod", "container", "deployment", "reason", "resource", "node", "key", "effect", "phase", "persistentvolumeclaim",
        "resourcequota", "type", "condition")
NS_Q = {
    "restarts": 'kube_pod_container_status_restarts_total{{namespace="{ns}"}}',
    "last_terminated": 'kube_pod_container_status_last_terminated_reason{{namespace="{ns}"}} == 1',
    "waiting": 'kube_pod_container_status_waiting_reason{{namespace="{ns}"}} == 1',
    "mem_working_set_mib": 'container_memory_working_set_bytes{{namespace="{ns}",container!="",container!="POD"}} / 1048576',
    "mem_limit_mib": 'kube_pod_container_resource_limits{{namespace="{ns}",resource="memory"}} / 1048576',
    "ready": 'kube_pod_status_ready{{namespace="{ns}",condition="true"}}',
    "phase": 'kube_pod_status_phase{{namespace="{ns}"}} == 1',
    "deploy_available": 'kube_deployment_status_replicas_available{{namespace="{ns}"}}',
    "deploy_desired": 'kube_deployment_spec_replicas{{namespace="{ns}"}}',
    "quota": 'kube_resourcequota{{namespace="{ns}"}}',
    "pvc_phase": 'kube_persistentvolumeclaim_status_phase{{namespace="{ns}"}} == 1',
}
CL_Q = {
    "node_taint": "kube_node_spec_taint",
    "node_unschedulable": "kube_node_spec_unschedulable",
    "kube_system_available": 'kube_deployment_status_replicas_available{namespace="kube-system"}',
}


def prom(queries):
    out = []
    for name, q in queries.items():
        try:
            r = requests.get(f"{PROM}/api/v1/query", params={"query": q}, timeout=10).json()
        except Exception:
            continue
        for s in r.get("data", {}).get("result", [])[:40]:
            lab = ",".join(f"{k}={v}" for k, v in s["metric"].items() if k in SHOW)
            val = s["value"][1]
            out.append(f"[metric] {name}{{{lab}}} = {float(val):.4g}" if val.replace(".", "", 1).isdigit() else f"[metric] {name}{{{lab}}} = {val}")
    return out


def k8sgpt(ns):
    if not shutil.which("k8sgpt"):
        return None
    out = {"analyze": run(["k8sgpt", "analyze", "--namespace", ns, "--output", "json"]).stdout}
    if os.getenv("K8SGPT_EXPLAIN") == "1":
        out["explain"] = run(["k8sgpt", "analyze", "--namespace", ns, "--explain", "--output", "json"]).stdout
    return out


# ---------- one trial ----------
def trial(fault, rep, settle):
    f = FAULTS[fault]
    sid, ns = secrets.token_hex(5), f"t-{secrets.token_hex(4)}"
    print(f"[{time.strftime('%H:%M:%S')}] {fault:15s} rep={rep} ns={ns} id={sid}", flush=True)
    baseline(ns)
    t_inj = time.time()
    try:
        f["inject"](ns)
        time.sleep(settle)
        pod = bad_pod(ns)
        minutes = int((time.time() - t_inj) // 60) + 2
        src = gather(ns, pod, minutes)
        snap = dict(id=sid, ns=ns, pod=pod, alert=ALERT.format(ns=ns), settle=settle, minutes=minutes,
                    collected_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), sources=src, k8sgpt=k8sgpt(ns))
    finally:
        if f.get("restore"):
            f["restore"](ns)
        run(["kubectl", "delete", "ns", ns, "--wait=false"])
    text = json.dumps(snap["sources"]).lower()
    manifested = bool(re.search(f["evidence"], text, re.I))
    # fault keys with "_" never occur in real evidence; finding one means the label leaked
    leaks = [w for w in {fault, fault.replace("_", "-")} if "_" in fault and w in text]
    json.dump(snap, open(f"{SNAP}/{sid}.json", "w"))
    label = dict(id=sid, fault=fault, layer=f["layer"], category=f["category"], rep=rep,
                 manifested=manifested, label_leak=leaks, n_lines=sum(len(v) for v in src.values()))
    with open(LABELS, "a") as fh:
        fh.write(json.dumps(label) + "\n")
    flag = "" if manifested else "  WARNING: fault evidence not found, check this fault"
    flag += f"  LEAK: {leaks}" if leaks else ""
    print(f"    saved, lines={label['n_lines']} manifested={manifested}{flag}", flush=True)


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("--reps", type=int, default=5)
    a.add_argument("--settle", type=int, default=90)
    a.add_argument("--faults", nargs="*", default=list(FAULTS))
    a.add_argument("--seed", type=int, default=7)
    x = a.parse_args()
    os.makedirs(SNAP, exist_ok=True); os.makedirs(os.path.dirname(LABELS), exist_ok=True)
    done = {}
    if os.path.exists(LABELS):
        for l in open(LABELS):
            r = json.loads(l)
            done[r["fault"]] = done.get(r["fault"], 0) + 1
    plan = [(f, rep) for rep in range(x.reps) for f in x.faults if done.get(f, 0) <= rep]
    random.Random(x.seed).shuffle(plan)  # random order: no time-of-day or cluster-age confound per fault
    print(f"{len(plan)} trials to run")
    for fault, rep in plan:
        trial(fault, rep, x.settle)
