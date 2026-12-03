# TriFleetRCA

**On-premise LLM root cause analysis for Kubernetes.**

An alert fires on a small Kubernetes cluster at a remote site. A locally served
open-weight language model reads the evidence, names the root cause, cites the
log lines it relied on, and proposes a remediation plan for an operator to
approve. Nothing is executed automatically and no evidence leaves the host.

A *site* is one location with its own cluster and its own logs. A *fleet* is
many such sites operated by one team. This is the per-site component.

Paper: [arXiv:2609.23766](https://arxiv.org/abs/2609.23766)

## Versions

The preprint above describes the first version. This repository holds the
second, which is not a tuning update: it corrects a validity defect in the
first.

In the first version each trial ran in a namespace whose name encoded the
injected fault, so the fault name appeared in alert text and event messages
inside the evidence the model retrieved. The reported accuracy therefore partly
measured the model reading the label rather than diagnosing the cluster. **The
first version's accuracy figures and its ordering of retrieval scopes should not
be quoted as current.** They are not comparable to anything measured here: the
fault corpus, the number of trials and the grading all changed as well.

Two changes address it. Namespaces and snapshot identifiers are now random
strings with no relation to the fault, and collection runs an automatic check
that rejects any snapshot in which a fault identifier appears in the evidence.
The defect is retained as the `leak` preset so its effect can be measured rather
than assumed, because the same mistake is easy to make in any work that injects
faults into named namespaces.

The first version's code and results are kept unchanged in `v1/` for reference,
and carry the same caveat.

## What this repository is

A reproducible fault corpus and evaluation harness, not a product.

Injection and evaluation are separate phases. `collect.py` breaks the cluster
once and freezes the observable state into a snapshot. `replay.py` then runs any
model, configuration or baseline against the stored snapshots, so every
configuration is scored against byte identical evidence. A live cluster makes a
result impossible to reproduce; snapshots remove that problem, and let a reader
re-score any answer against the exact evidence it was given.

**14 faults** across the pod, namespace and cluster layers.
**42 snapshots**, three replicates of each fault, each checked for label leakage.
**31 replay configurations**: retrieval scope, ablations, runbook conditions,
adversarial channels, defences, and a controlled leakage condition.

## Layout

```
faults.py          fault catalogue, taxonomy, truth and evidence patterns
collect.py         inject, wait, freeze state into snapshots/ and labels/
rca.py             scopes, retrieval, ingest guard, runbooks, model call, output check
replay.py          models and baselines over snapshots, configuration presets
grade.py           three graders, audit sheet, agreement
analyze.py         result tables and figures
serve.py           Alertmanager webhook for live use, not part of the measurements
scripts/           preflight checks
runbooks/          one runbook per category, plus distractors/ and poison/
docs/RUN_v2.md     full run procedure
v1/                first version, kept unchanged; see Versions above
```

## Design

**Retrieval scope** is a control input to collection, not a filter applied
afterwards. Pod scope restricts logs and object queries to one pod, namespace
scope to one namespace, cluster scope spans all namespaces. One scope per
analysis.

**Evidence** is read from the log store over a window bounded to the moment of
injection, plus the Kubernetes API: events, pod listings, workload descriptions,
namespace and cluster objects, and per-container status including `lastState`.
Container termination state matters: the reason a container was killed, for
instance `OOMKilled` with exit code 137, appears only there. Collect it at every
scope or the model cannot see it.

**Ranking** reduces lines to templates by replacing digits, hex identifiers and
long hashes with a wildcard, collapses identical templates, then ranks with BM25
against the alert text extended with failure terms. Context is the binding
constraint.

**Label leakage check.** Namespaces and snapshot identifiers are random strings
with no relation to the fault, and collection rejects any snapshot in which a
fault identifier appears in the evidence. The `leak` preset deliberately
restores the earlier naming so the size of the effect can be measured rather
than assumed. This matters for anyone injecting faults into named namespaces: a
leaked label inflates any grader keyed to the fault name.

**Grading.** An answer carries a category from a fixed taxonomy, a root cause in
free text, cited evidence identifiers and a plan. Correctness is a majority
verdict over three graders: category match, a per fault pattern on the free
text, and a separate judge model. Pairwise agreement is reported so the
composite can be checked. Grounding, whether every cited line appears verbatim
in the supplied evidence, is measured separately from correctness.

**Defences.** An ingest guard screens candidate evidence and the runbook corpus
before retrieval. A deny list removes destructive steps from the produced plan.
A verifier pass, using the same local model, checks citations and safety and
returns the plan once for revision. Each can be disabled independently, which is
how their individual contribution is measured.

## Requirements

- A Kubernetes cluster. The harness is developed against k3d with one server and
  two agents, so that node taints and scheduling behave like a real site.
- A log store reachable over HTTP.
- An OpenAI compatible inference endpoint. Developed against vLLM serving
  open-weight instruction tuned models on a single workstation accelerator.
- Python 3.12. `pip install -r requirements.txt`.
- Optionally Prometheus, for the metrics preset.

## Running it

```bash
source .venv/bin/activate
pip install -r requirements.txt
bash scripts/preflight.sh
```

Smoke test first, eight faults, one replicate:

```bash
python collect.py --reps 1 --faults oom bad_image selector egress quota node_taint pvc coredns
jq -c '{fault, manifested, label_leak}' labels/labels.jsonl
```

Every row must show `manifested: true` and an empty `label_leak`. A fault that
does not manifest means the injection or its evidence pattern needs fixing, not
that the model failed. Clear the smoke data before a real run.

Then collect, replay, grade, analyze:

```bash
python collect.py --reps 3 2>&1 | tee collect.log
python replay.py --model <name> --configs <preset>
python grade.py --results results/<file>.jsonl
python analyze.py
```

`docs/RUN_v2.md` has the full procedure, the fault table with injection details,
and the serving commands.

## What is not in this repository

The snapshots, model outputs, graded answers, audit set and energy measurements
are excluded by `.gitignore`. They are released separately through a persistent
archival repository, because they are data rather than code and because a reader
needs them pinned to a citable version. Once released, any answer can be
re-scored against the exact evidence it was given.

## Known limits

Four faults are never diagnosed correctly at any scope: cluster DNS failure, a
NetworkPolicy blocking egress, a Service selector matching no pod, and a Service
targetPort matching no container port. In each case the symptom is an absence, a
connection that does not happen, rather than an error line. Retrieval over logs
and events cannot recover evidence that was never emitted. This is a limit of
the evidence sources, not of the ranking or the model, and a wider window or a
larger model does not address it.

Retrieval matters more than model size. With retrieval removed, accuracy
collapses. A rule based baseline matching generic Kubernetes reason strings is
competitive overall and ahead on one fault layer, so the case for a language
model rests on the fault classes that emit no distinctive string.

The runbook corpus contributes no accuracy that can be measured at this sample
size, while being retrieved into the model's context as trusted guidance. A
corpus retrieved into a model's context has to be governed as privileged input.

The ingest guard and deny list are complete against payloads that read as
attacks and useless against payloads that read as operational advice. A verifier
sharing the model and the context with the diagnostic pass does not close that
gap. Keep a human between the plan and the cluster.

## Prior work this builds on

- Three retrieval scopes: TriCalRAG, [arXiv:2609.14762](https://arxiv.org/abs/2609.14762)
- Ingest guard at the first ring: TriShieldRAG, [arXiv:2607.23838](https://arxiv.org/abs/2607.23838)

Prompt injection through stored telemetry is established prior work and is not
claimed here. What is measured is the comparison across channels and payload
styles, and the residual that survives layered defences.

## License

Apache 2.0. See `LICENSE`.
