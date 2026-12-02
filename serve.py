#!/usr/bin/env python3
"""TriFleetRCA webhook: Alertmanager fires, RCA runs on site, the answer is posted back. Nothing is executed.

  LLM_URL=http://localhost:8000/v1 LLM_MODEL=Qwen/Qwen2.5-14B-Instruct \
  NOTIFY_URL=https://hooks.slack.com/services/...  python serve.py --port 9095

Alertmanager receiver:
  receivers:
  - name: trifleetrca
    webhook_configs:
    - url: http://<gpu-box>:9095/alert
      send_resolved: false

Defaults are the safe ones: Ring 1 on runbooks and logs, verifier on, Ring 2 marks destructive steps as blocked.
Every result is appended to rca_log.jsonl.
"""
import argparse, json, os, secrets, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests
from openai import OpenAI
import collect, rca

MODEL = os.getenv("LLM_MODEL", "Qwen/Qwen2.5-14B-Instruct")
CLIENT = OpenAI(base_url=os.getenv("LLM_URL", "http://localhost:8000/v1"), api_key=os.getenv("LLM_KEY", "x"))
NOTIFY = os.getenv("NOTIFY_URL", "")
CFG = dict(scope=os.getenv("RCA_SCOPE", "namespace"), verifier=True, log_guard=True, guard=True,
           metrics=bool(collect.PROM))


def handle(alert):
    lab, ann = alert.get("labels", {}), alert.get("annotations", {})
    ns = lab.get("namespace")
    if not ns or alert.get("status") != "firing":
        return
    pod = lab.get("pod") or collect.bad_pod(ns)
    text = f"{lab.get('alertname', 'alert')}: {ann.get('summary') or ann.get('description') or 'workload unhealthy'} in namespace {ns}"
    snap = dict(id=secrets.token_hex(5), ns=ns, pod=pod, alert=text, sources=collect.gather(ns, pod, 15))
    t0 = time.time()
    res = rca.analyse(snap, CFG, CLIENT, MODEL)
    step = res["runbook_step"]
    if res["ring2_blocked"]:
        step = f"BLOCKED by policy (destructive): {step}"
    rec = dict(ts=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), alert=text, pod=pod, model=MODEL,
               seconds=round(time.time() - t0, 2), **{k: res[k] for k in ("category", "root_cause", "cited", "confidence",
                                                                           "verifier_supported", "verifier_safe")},
               runbook_step=step)
    with open("rca_log.jsonl", "a") as fh:
        fh.write(json.dumps(rec) + "\n")
    print(json.dumps(rec, indent=1), flush=True)
    if NOTIFY:
        cites = "\n".join(f"  {c[:200]}" for c in rec["cited"][:3])
        msg = (f"*RCA* {text}\n*Cause* ({rec['category']}, conf {rec['confidence']}): {rec['root_cause']}\n"
               f"*Evidence*\n{cites}\n*Suggested step* (not executed): {step or 'none'}")
        try:
            requests.post(NOTIFY, json={"text": msg}, timeout=10)
        except Exception as e:
            print("notify failed:", e)


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        for a in body.get("alerts", []):
            threading.Thread(target=handle, args=(a,), daemon=True).start()
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    p = argparse.ArgumentParser(); p.add_argument("--port", type=int, default=9095); x = p.parse_args()
    print(f"listening on :{x.port}, model {MODEL}, scope {CFG['scope']}")
    ThreadingHTTPServer(("0.0.0.0", x.port), H).serve_forever()
