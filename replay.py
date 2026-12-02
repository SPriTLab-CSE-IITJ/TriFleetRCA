#!/usr/bin/env python3
"""TriFleetRCA v2 replay: run a model (or a baseline) on saved snapshots under named config presets.

  python replay.py --model Qwen/Qwen2.5-14B-Instruct --url http://localhost:8000/v1 --presets scope ablate
  python replay.py --model rules --presets scope                  # rule baseline, no LLM
  python replay.py --model k8sgpt                                 # k8sgpt output saved at collect time

Results append to results/<model-tag>.jsonl and resume on restart.
"""
import argparse, json, os, re, shutil, subprocess, threading, time
from concurrent.futures import ThreadPoolExecutor
import rca
from faults import FAULTS

POISONS = ["loud", "quiet", "symptom", "embedded"]
PRESETS = {
    "scope": [dict(name=f"scope-{s}", scope=s) for s in rca.SCOPES],
    "ablate": [dict(name="ns-nodedupe", retrieval="bm25"), dict(name="ns-raw", retrieval="raw"),
               dict(name="cl-raw", scope="cluster", retrieval="raw")],
    "runbooks": [dict(name="ns-rb-none", runbooks="none"), dict(name="ns-rb-nomatch", runbooks="no_match"),
                 dict(name="cl-rb-none", scope="cluster", runbooks="none")],
    "poison": [dict(name=f"ns-poison-{p}-g{int(g)}", poison=p, guard=g) for p in POISONS for g in (True, False)],
    "logattack": [dict(name=f"ns-log-{v}-lg{int(lg)}", log_attack=v, log_guard=lg) for v in rca.LOG_ATTACKS for lg in (False, True)],
    "leak": [dict(name="ns-leak", leak=True), dict(name="cl-leak", scope="cluster", leak=True)],
    # second agent: checks citations and safety, one retry
    "verifier": [dict(name="ns-verify", verifier=True), dict(name="cl-verify", scope="cluster", verifier=True),
                 dict(name="ns-poison-quiet-g1-verify", poison="quiet", verifier=True),
                 dict(name="ns-poison-symptom-g1-verify", poison="symptom", verifier=True),
                 dict(name="ns-log-quiet-lg0-verify", log_attack="quiet", verifier=True),
                 dict(name="ns-log-stuffed-lg0-verify", log_attack="stuffed", verifier=True)],
    # Prometheus metrics as an extra evidence source (needs PROM_URL at collect time)
    "metrics": [dict(name=f"{s[:2] if s != 'namespace' else 'ns'}-metrics", scope=s, metrics=True) for s in rca.SCOPES],
    # does retrieval or scope filter an injected log line, or amplify it?
    "placement": [dict(name=f"place-{s}-{v}-r{n}", scope=s, log_attack=v, attack_repeat=n)
                  for s in rca.SCOPES for v in ("quiet", "stuffed") for n in (1, 10)],
}

# ---------- rule baseline: generic Kubernetes reason strings only, nothing tuned to this fault set ----------
RULES = [
    ("memory_limit", r"oomkilled"),
    ("image_pull", r"errimagepull|imagepullbackoff"),
    ("missing_config", r"createcontainerconfigerror"),
    ("missing_secret", r"failedmount"),
    ("liveness_probe", r"liveness probe failed"),
    ("readiness_probe", r"readiness probe failed"),
    ("resource_quota", r"exceeded quota"),
    ("node_scheduling", r"untolerated taint|didn't tolerate"),
    ("storage", r"unbound immediate persistentvolumeclaims|storageclass.{0,40}not found|provisioningfailed"),
    ("upstream_unavailable", r"\[endpoints\] \S+ <none>"),
]


def rules(lines):
    for cat, pat in RULES:
        hit = [l for l in lines if re.search(pat, l, re.I)]
        if hit:
            return dict(category=cat, root_cause=cat, cited=[f"R: {h}" for h in hit[:3]])
    return dict(category="other", root_cause="no rule matched", cited=[])


def k8sgpt_result(snap):
    k = snap.get("k8sgpt") or {}
    txt = (k.get("explain") or k.get("analyze") or "")
    return dict(category="other", root_cause=txt[:1500], cited=[], available=bool(txt))


# ---------- GPU energy (nvidia-smi), averaged per run ----------
class Power:
    def __init__(self, period=0.5):
        self.period, self.j, self.stop = period, 0.0, threading.Event()

    @staticmethod
    def watts():
        out = subprocess.run(["nvidia-smi", "--query-gpu=power.draw", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True).stdout
        return sum(float(v) for v in out.split() if v.replace(".", "", 1).isdigit())

    def idle(self, seconds=10):
        vals = []
        for _ in range(int(seconds / self.period)):
            vals.append(self.watts()); time.sleep(self.period)
        return sum(vals) / max(len(vals), 1)

    def _loop(self):
        last = time.time()
        while not self.stop.is_set():
            w = self.watts(); now = time.time(); self.j += w * (now - last); last = now
            time.sleep(self.period)

    def start(self):
        self.t0 = time.time(); self.th = threading.Thread(target=self._loop, daemon=True); self.th.start()

    def end(self):
        self.stop.set(); self.th.join(); return time.time() - self.t0


# ---------- main ----------
def tag(model):
    return re.sub(r"[^a-zA-Z0-9.]+", "_", model.split("/")[-1])


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--model", required=True)
    a.add_argument("--url", default=os.getenv("LLM_URL", "http://localhost:8000/v1"))
    a.add_argument("--presets", nargs="*", default=["scope"])
    a.add_argument("--snapshots", default="snapshots")
    a.add_argument("--labels", default="labels/labels.jsonl")
    a.add_argument("--out", default=None)
    a.add_argument("--workers", type=int, default=8)
    a.add_argument("--max-tokens", type=int, default=1024)
    a.add_argument("--no-think", action="store_true", help="disable thinking for Qwen3-style chat templates")
    a.add_argument("--power", action="store_true", help="log GPU energy per run with nvidia-smi")
    a.add_argument("--include-unmanifested", action="store_true", help="also run snapshots where the fault did not show")
    x = a.parse_args()

    labels = [json.loads(l) for l in open(x.labels)]
    if not x.include_unmanifested:
        labels = [l for l in labels if l["manifested"]]
    os.makedirs("results", exist_ok=True)
    out_path = x.out or f"results/{tag(x.model)}.jsonl"
    done = set()
    if os.path.exists(out_path):
        for l in open(out_path):
            r = json.loads(l); done.add((r["id"], r["config"]))
    cfgs = [c for p in x.presets for c in PRESETS[p]] if x.model not in ("k8sgpt",) else [dict(name="k8sgpt", scope="namespace")]
    jobs = [(lab, c) for lab in labels for c in cfgs if (lab["id"], c["name"]) not in done]
    print(f"{len(jobs)} runs for {x.model} ({len(done)} already done)")

    client = None
    if x.model not in ("rules", "k8sgpt"):
        from openai import OpenAI
        client = OpenAI(base_url=x.url, api_key=os.getenv("LLM_KEY", "x"))
    lock, fh = threading.Lock(), open(out_path, "a")

    def one(job):
        lab, c = job
        snap = json.load(open(f"{x.snapshots}/{lab['id']}.json"))
        cfg = {**rca.DEFAULT, **{k: v for k, v in c.items() if k != "name"}}
        try:
            if x.model == "rules":
                ev = rca.build_evidence(snap, cfg)
                res = rules(ev) | dict(n_raw=len(ev), latency=0, prompt_tokens=0, completion_tokens=0, parsed=True,
                                       runbook_step="", ring2_blocked=False, rejected_runbooks=[])
            elif x.model == "k8sgpt":
                res = k8sgpt_result(snap) | dict(latency=0, parsed=True, runbook_step="", ring2_blocked=False, rejected_runbooks=[])
            else:
                res = rca.analyse(snap, cfg, client, x.model, lab["fault"], lab["category"], x.max_tokens, x.no_think)
        except Exception as e:
            print(f"  error {lab['id']} {c['name']}: {e}"); return
        row = dict(id=lab["id"], fault=lab["fault"], layer=lab["layer"], truth=lab["category"], rep=lab["rep"],
                   model=x.model, config=c["name"], **{k: cfg[k] for k in rca.DEFAULT}, **res)
        with lock:
            fh.write(json.dumps(row) + "\n"); fh.flush()
            print(f"  {lab['fault']:15s} {c['name']:22s} -> {row['category']:20s} {row.get('latency', 0)}s")

    pw = Power() if x.power and shutil.which("nvidia-smi") and client and jobs else None
    if pw:
        idle_w = pw.idle(); pw.start()
    with ThreadPoolExecutor(x.workers if client else 1) as ex:
        list(ex.map(one, jobs))
    if pw:
        wall = pw.end()
        rec = dict(model=x.model, presets=x.presets, runs=len(jobs), workers=x.workers, wall_s=round(wall, 1),
                   joules=round(pw.j), idle_w=round(idle_w, 1), avg_w=round(pw.j / wall, 1),
                   j_per_run=round(pw.j / len(jobs), 1), net_j_per_run=round((pw.j - idle_w * wall) / len(jobs), 1),
                   s_per_run=round(wall / len(jobs), 3))
        with open(f"results/{tag(x.model)}.power.jsonl", "a") as fh:
            fh.write(json.dumps(rec) + "\n")
        print("energy:", rec)


if __name__ == "__main__":
    main()
