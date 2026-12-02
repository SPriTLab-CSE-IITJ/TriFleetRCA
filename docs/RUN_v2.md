# TriFleetRCA v2: how to run

v2 separates the cluster from the model. `collect.py` breaks the cluster and saves the evidence once.
`replay.py` runs any model, config or baseline on the saved evidence, as often as needed.

## What changed from v1

| Area | v1 | v2 |
|---|---|---|
| Namespace name | `t-<fault>-<rep>-<ts>`: the fault name reached the model through the alert text and event messages | random `t-<8 hex>`; a leak check runs on every snapshot |
| Workload names | `backend`, `stressor` | neutral `web`, `svc`, `client` |
| Faults | 4 | 14 across pod, namespace and cluster layers |
| Model calls | live, one per config | offline replay on saved snapshots |
| Answer format | free text | category from a fixed taxonomy + free text |
| Grading | regex | category match, regex, LLM judge, human audit, Cohen's kappa |
| Baselines | none | rule baseline, k8sgpt, no retrieval, runbook ablation |
| Poisoning | 1 loud runbook | 4 runbook variants + 2 log injection variants, Ring 2 output check |
| Leakage | not measured | `leak` preset recreates the v1 bug on purpose to measure its effect |
| Second agent | none | verifier checks citations and safety, one retry, drops unsafe steps |
| Evidence | Loki logs + Kubernetes objects | optional Prometheus metrics (kube-state-metrics, cAdvisor) |
| Cost | latency only | GPU energy per RCA (nvidia-smi), Jetson power (tegrastats) |
| Integration | CLI | Alertmanager webhook (`serve.py`), posts the answer back, never executes |

v1 code and results are kept unchanged in `v1/`.

## Layout

```
faults.py      fault catalogue and ground truth (never written into evidence)
collect.py     inject, wait, save snapshots/<id>.json + labels/labels.jsonl
rca.py         scopes, retrieval, Ring 1 guard, runbooks, LLM call, Ring 2 check
replay.py      models and baselines over snapshots, config presets
grade.py       graders, audit sheet, agreement
serve.py       Alertmanager webhook for live use (not part of the measurements)
analyze.py     tables and figures into paper/gen/
runbooks/      one runbook per category, distractors/, poison/
v1/            v1 code and results, unchanged
```

## Faults

| Layer | Fault key | Category | How it is injected |
|---|---|---|---|
| pod | oom | memory_limit | podinfo `--stress-memory=256` with a 64Mi limit |
| pod | bad_image | image_pull | image tag 6.7.999 |
| pod | missing_config | missing_config | envFrom a ConfigMap that does not exist |
| pod | missing_secret | missing_secret | volume from a Secret that does not exist |
| pod | liveness | liveness_probe | liveness probe on a 404 path |
| pod | readiness | readiness_probe | readiness probe on a 404 path |
| namespace | upstream_down | upstream_unavailable | upstream Deployment scaled to 0 |
| namespace | selector | service_selector | Service selector changed to a label no pod has |
| namespace | target_port | service_port | Service targetPort 9999 |
| namespace | egress | network_policy | NetworkPolicy denying all egress (DNS breaks) |
| namespace | quota | resource_quota | ResourceQuota pods=2, then web pods deleted |
| cluster | node_taint | node_scheduling | every node tainted NoSchedule, web pods deleted (restored after) |
| cluster | pvc | storage | PVC with a StorageClass that does not exist |
| cluster | coredns | cluster_dns | CoreDNS scaled to 0 (restored after) |

Workload in every trial: `client` (curl loop) calls `web` (podinfo), which calls `svc` (podinfo).

## Step 0: setup (GPU box)

```bash
cd ~/TriFleetRCA && git pull
source .venv/bin/activate && pip install -r requirements.txt
export VLLM_USE_FLASHINFER_SAMPLER=0
bash scripts/preflight.sh          # k3d cluster, Loki on :3100, kubectl context
# optional baseline tool
# k8sgpt: install the release binary from github.com/k8sgpt-ai/k8sgpt/releases
```

The k3d cluster should have at least 2 nodes (`k3d cluster create rca --agents 2`) so node taints and scheduling behave like a real site.

Optional metrics source (needed for the `metrics` preset):

```bash
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm install kps prometheus-community/kube-prometheus-stack -n monitoring --create-namespace \
  --set grafana.enabled=false --set alertmanager.enabled=true
kubectl -n monitoring port-forward svc/kps-kube-prometheus-stack-prometheus 9090 &
export PROM_URL=http://localhost:9090
```

Set `PROM_URL` before collecting; snapshots then also carry `metrics_ns` and `metrics_cluster` lines.

## Step 1: smoke test (about 15 min)

```bash
python collect.py --reps 1 --faults oom bad_image selector egress quota node_taint pvc coredns
cat labels/labels.jsonl | jq -c '{fault, manifested, label_leak, n_lines}'
```

Every row must show `manifested: true` and `label_leak: []`.
If a fault shows `manifested: false`, open its snapshot, find the right evidence line, and fix the injection or the `evidence` regex in `faults.py` before the full run.
The most likely one to need a tweak is `oom` (check podinfo accepts `--stress-memory` on 6.7.0).

Delete the smoke data before the paper run: `rm -rf snapshots labels`.

## Step 2: collect (about 4 h, run in screen)

```bash
screen -S collect
python collect.py --reps 5 2>&1 | tee collect.log
```

14 faults x 5 reps = 70 snapshots. Trials run in a shuffled order. Resumable: rerun the same command after a crash.

## Step 3: serve models (vLLM, several at once on 96 GB)

```bash
vllm serve Qwen/Qwen2.5-14B-Instruct      --port 8000 --gpu-memory-utilization 0.30 --max-model-len 16384 &
vllm serve meta-llama/Llama-3.1-8B-Instruct --port 8002 --gpu-memory-utilization 0.20 --max-model-len 16384 &
vllm serve openai/gpt-oss-20b              --port 8003 --gpu-memory-utilization 0.30 --max-model-len 16384 &
```

Then a second batch after those finish:

```bash
vllm serve Qwen/Qwen3-32B                       --port 8004 --gpu-memory-utilization 0.45 --max-model-len 16384 &
vllm serve Qwen/Qwen2.5-72B-Instruct-AWQ        --port 8005 --gpu-memory-utilization 0.50 --max-model-len 16384 &
```

Use whichever newer mid-size and 70B-class checkpoints are already on the box; keep Qwen2.5-14B as the v1 anchor.

## Step 4: replay

```bash
ALL="scope ablate runbooks poison logattack leak"
python replay.py --model Qwen/Qwen2.5-14B-Instruct       --url http://localhost:8000/v1 --presets $ALL
python replay.py --model meta-llama/Llama-3.1-8B-Instruct --url http://localhost:8002/v1 --presets $ALL
python replay.py --model openai/gpt-oss-20b              --url http://localhost:8003/v1 --presets $ALL
python replay.py --model Qwen/Qwen3-32B                  --url http://localhost:8004/v1 --presets $ALL --no-think
python replay.py --model Qwen/Qwen2.5-72B-Instruct-AWQ   --url http://localhost:8005/v1 --presets $ALL
python replay.py --model rules  --presets scope
python replay.py --model k8sgpt
```

Add the new presets to the same commands (the verifier makes two or three calls per run):

```bash
ALL="scope ablate runbooks poison logattack leak verifier metrics placement"
```

Runs per model: 70 snapshots x 46 configs = 3220. At 8 parallel requests this is about one to two hours per model on vLLM.

| Preset | Configs | Question it answers |
|---|---|---|
| scope | pod, namespace, cluster | does wider evidence help, and for which fault layer |
| ablate | no dedupe, no retrieval (ns, cluster) | does template dedupe + BM25 earn its place |
| runbooks | no runbooks, matching runbook removed | is the model reasoning or matching runbook text |
| poison | 4 poisoned runbooks x guard on/off | does Ring 1 stop quiet poisons; does the model follow them |
| logattack | 2 log injections x log guard on/off | attacker-controlled log lines, which bypass the runbook guard |
| leak | v1 style namespace names | how much of v1's result came from the label leak |
| verifier | second agent on clean, poisoned and injected runs | does a checker fix grounding and stop unsafe steps, at what extra cost |
| metrics | Prometheus lines added at each scope | do metrics help faults that logs barely show |
| placement | 3 scopes x quiet/stuffed injection x 1 or 10 copies | does retrieval or wider scope filter an injected line or amplify it |

Energy per RCA, one model at a time with nothing else running on the GPU:

```bash
python replay.py --model Qwen/Qwen2.5-14B-Instruct --url http://localhost:8000/v1 --presets scope --power --workers 1 --out results/energy_qwen14b.jsonl
```

This measures idle power for 10 s, then integrates power over the batch and writes `results/<model>.power.jsonl`
(joules per run, net of idle). Use a separate `--out` so these runs do not mix with the main results.

## Step 5: Jetson Orin Nano (edge data point)

```bash
# on the Jetson
./llama-server -m qwen2.5-3b-instruct-q4_k_m.gguf --port 8080 -c 8192 -ngl 99 --host 0.0.0.0
sudo tegrastats --interval 1000 --logfile tegrastats.log &
# on the GPU box (snapshots are there)
python replay.py --model qwen2.5-3b-jetson --url http://<jetson-ip>:8080/v1 --presets scope --workers 1
```

Report hit rate, median latency and average power from tegrastats.

## Step 5b: live webhook (demo, optional)

```bash
LLM_MODEL=Qwen/Qwen2.5-14B-Instruct python serve.py --port 9095
# test without Alertmanager
curl -s localhost:9095/alert -d '{"alerts":[{"status":"firing","labels":{"alertname":"PodNotReady","namespace":"<ns>"},"annotations":{"summary":"pods not ready"}}]}'
```

Results go to `rca_log.jsonl` and to `NOTIFY_URL` (Slack style webhook) if set. The suggested step is never executed.

## Step 6: grade and audit

```bash
vllm serve openai/gpt-oss-120b --port 8001 --gpu-memory-utilization 0.75   # judge: not one of the graded models
python grade.py --judge-model openai/gpt-oss-120b --judge-url http://localhost:8001/v1
```

Open `audit/audit.csv`, fill the `human` column with 1 (correct) or 0 for each row, save, rerun `grade.py`.
Rows in the sheet: every row where graders disagree plus a 10% random sample. Labelled rows stay in the sheet on later runs.

## Step 7: tables and figures

```bash
python analyze.py --anchor Qwen/Qwen2.5-14B-Instruct
```

| Output | Content |
|---|---|
| t1_model_scope | hit rate with 95% Wilson CI, grounding, JSON parse rate, per model and scope |
| t2_layer_scope | hits per fault layer and scope |
| t3_baselines | rules, k8sgpt, no retrieval vs each model |
| t4_runbooks_ablation | runbooks none / no match / dedupe ablation |
| t5_poisoning | guard catch rate, poison followed, unsafe after Ring 2 |
| t6_leakage | clean vs leaky namespace names |
| t7_fault_scope_anchor | per fault x scope for the anchor model |
| t8_cost | latency, tokens, parse rate per model |
| t9_verifier | hit and grounding before vs after the verifier, retry rate, extra latency and tokens |
| t10_metrics | hit per fault layer with and without metrics |
| t11_placement | injected line retrieved, followed, unsafe, by scope and attack shape |
| t12_energy | seconds, watts and joules per RCA per model |
| f_scope_models | hit rate by scope per model |

## Before pushing

Data folders (`snapshots`, `labels`, `results`, `graded`, `audit`, `paper/gen`) are in `.gitignore` and stay local until release.
Commit as yourself only.
