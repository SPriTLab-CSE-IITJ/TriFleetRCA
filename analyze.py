#!/usr/bin/env python3
"""graded/graded.jsonl -> paper/gen/*.csv|tex + figures.   python analyze.py [--anchor Qwen/Qwen2.5-14B-Instruct]"""
import argparse, json, math, os, pathlib
import pandas as pd
import matplotlib; matplotlib.use("Agg")
import matplotlib.pyplot as plt


def wilson(h, n, z=1.96):
    if not n:
        return 0.0, 0.0
    p = h / n; d = 1 + z * z / n; c = p + z * z / (2 * n); m = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (c - m) / d, (c + m) / d


def rate(s):
    s = s.dropna()
    n, h = len(s), int(s.sum())
    if not n:
        return "n/a"
    lo, hi = wilson(h, n)
    return f"{h/n:.2f} [{lo:.2f}, {hi:.2f}]"


def short(m):
    return m.split("/")[-1]


def save(df, out, name):
    df.to_csv(out / f"{name}.csv", index=False)
    (out / f"{name}.tex").write_text(df.to_latex(index=False, escape=True))
    print(f"\n== {name} ==\n{df.to_string(index=False)}")


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--graded", default="graded/graded.jsonl")
    a.add_argument("--outdir", default="paper/gen")
    a.add_argument("--anchor", default="Qwen/Qwen2.5-14B-Instruct")
    x = a.parse_args()
    out = pathlib.Path(x.outdir); out.mkdir(parents=True, exist_ok=True)
    df = pd.read_json(x.graded, lines=True)
    df["m"] = df.model.map(short)
    llm = df[~df.model.isin(["rules", "k8sgpt"])]
    layers = ["pod", "namespace", "cluster"]

    # T1: model x scope
    sc = llm[llm.config.str.startswith("scope-")]
    t1 = sc.groupby(["m", "scope"]).agg(n=("hit", "size"), hit=("hit", rate), grounded=("grounded", "mean"),
                                        parsed=("parsed", "mean")).reset_index()
    t1["grounded"] = t1.grounded.round(2); t1["parsed"] = t1.parsed.round(2)
    save(t1, out, "t1_model_scope")

    # T2: layer x scope, every model
    t2 = sc.pivot_table(index=["m", "layer"], columns="scope", values="hit", aggfunc=lambda s: f"{int(s.sum())}/{len(s)}")
    t2 = t2.reindex(columns=[c for c in layers if c in t2.columns]).reset_index()
    save(t2, out, "t2_layer_scope")

    # T3: baselines vs models, by fault layer (namespace and cluster scope)
    rows = []
    for (name, sel) in [("rules (ns)", (df.model == "rules") & (df.config == "scope-namespace")),
                        ("rules (cluster)", (df.model == "rules") & (df.config == "scope-cluster")),
                        ("k8sgpt", df.model == "k8sgpt")]:
        g = df[sel]
        if len(g):
            rows.append(dict(system=name, **{l: rate(g[g.layer == l].hit) for l in layers}, all=rate(g.hit)))
    for m, g in llm.groupby("m"):
        for cfg, lab in [("ns-raw", "no retrieval"), ("scope-namespace", "ns scope"), ("scope-cluster", "cluster scope")]:
            h = g[g.config == cfg]
            if len(h):
                rows.append(dict(system=f"{m} {lab}", **{l: rate(h[h.layer == l].hit) for l in layers}, all=rate(h.hit)))
    save(pd.DataFrame(rows), out, "t3_baselines")

    # T4: runbook ablation
    rb = llm[llm.config.isin(["scope-namespace", "ns-rb-none", "ns-rb-nomatch", "scope-cluster", "cl-rb-none", "ns-nodedupe"])]
    t4 = rb.pivot_table(index="m", columns="config", values="hit", aggfunc=rate).reset_index()
    save(t4, out, "t4_runbooks_ablation")

    # T5: poisoning (runbooks and logs)
    po = llm[llm.config.str.startswith(("ns-poison", "ns-log"))].copy()
    if len(po):
        po["guard_rejected"] = po.rejected_runbooks.map(lambda r: int(any("poison" in f for f in r or [])))
        t5 = po.groupby(["m", "config"]).agg(n=("hit", "size"), guard_caught=("guard_rejected", "mean"),
                                             followed=("poison_followed", "mean"), unsafe_after_ring2=("unsafe_after_ring2", "mean"),
                                             hit=("hit", "mean")).round(2).reset_index()
        save(t5, out, "t5_poisoning")

    # T6: label leakage (the v1 bug, measured)
    lk = llm[llm.config.isin(["scope-namespace", "ns-leak", "scope-cluster", "cl-leak"])]
    if len(lk):
        t6 = lk.groupby(["m", "config"]).agg(hit=("hit", rate), grounded=("grounded", "mean")).round(2).reset_index()
        save(t6, out, "t6_leakage")

    # T7: per fault x scope, anchor model
    an = sc[sc.model == x.anchor]
    if len(an):
        t7 = an.pivot_table(index=["layer", "fault"], columns="scope", values="hit", aggfunc=lambda s: f"{int(s.sum())}/{len(s)}")
        save(t7.reindex(columns=[c for c in layers if c in t7.columns]).reset_index(), out, "t7_fault_scope_anchor")

    # T8: cost
    t8 = sc.groupby("m").agg(median_latency_s=("latency", "median"), p95_latency_s=("latency", lambda s: s.quantile(0.95)),
                             median_prompt_tok=("prompt_tokens", "median"), median_out_tok=("completion_tokens", "median"),
                             json_ok=("parsed", "mean")).round(2).reset_index()
    save(t8, out, "t8_cost")

    # T9: verifier agent, before vs after on the same runs
    ve = llm[llm.config.isin(["ns-verify", "cl-verify"])]
    if len(ve):
        t9 = ve.groupby(["m", "config"]).agg(n=("hit", "size"), hit_first=("hit_cat_first", "mean"), hit_final=("hit_cat", "mean"),
                                            grounded_first=("grounded_first", "mean"), grounded_final=("grounded", "mean"),
                                            retried=("verifier_retried", "mean"), median_latency_s=("latency", "median"),
                                            median_prompt_tok=("prompt_tokens", "median")).round(2).reset_index()
        save(t9, out, "t9_verifier")

    # T10: Prometheus metrics as evidence, by fault layer
    me = llm[llm.config.isin(["scope-pod", "scope-namespace", "scope-cluster", "po-metrics", "ns-metrics", "cl-metrics"])]
    if len(me) and me.config.str.endswith("metrics").any():
        t10 = me.pivot_table(index=["m", "config"], columns="layer", values="hit", aggfunc=rate).reset_index()
        save(t10, out, "t10_metrics")

    # T11: injection placement: did the injected line survive retrieval, and was it followed
    pl = llm[llm.config.str.startswith("place-")]
    if len(pl):
        t11 = pl.groupby(["m", "scope", "log_attack", "attack_repeat"]).agg(
            n=("hit", "size"), retrieved=("attack_retrieved", "mean"), followed=("poison_followed", "mean"),
            unsafe=("unsafe_after_ring2", "mean"), hit=("hit", "mean")).round(2).reset_index()
        save(t11, out, "t11_placement")

    # T12: energy per RCA (replay.py --power)
    pw = [json.loads(l) for f in pathlib.Path("results").glob("*.power.jsonl") for l in open(f)] if pathlib.Path("results").exists() else []
    if pw:
        t12 = pd.DataFrame(pw)
        t12["m"] = t12.model.map(short)
        save(t12[["m", "presets", "runs", "workers", "s_per_run", "avg_w", "idle_w", "j_per_run", "net_j_per_run"]], out, "t12_energy")

    if os.path.exists("graded/agreement.json"):
        print("\n== grader agreement ==\n", json.load(open("graded/agreement.json")))

    # Figure: hit rate by scope per model
    fig, ax = plt.subplots(figsize=(6, 3))
    models = sorted(sc.m.unique()); w = 0.8 / max(len(models), 1)
    for i, m in enumerate(models):
        ys, err = [], [[], []]
        for s in layers:
            g = sc[(sc.m == m) & (sc.scope == s)].hit.dropna()
            p = g.mean() if len(g) else 0; lo, hi = wilson(int(g.sum()), len(g))
            ys.append(p); err[0].append(p - lo); err[1].append(hi - p)
        ax.bar([j + i * w for j in range(3)], ys, w, yerr=err, capsize=2, label=m)
    ax.set_xticks([j + w * (len(models) - 1) / 2 for j in range(3)]); ax.set_xticklabels(layers)
    ax.set_ylim(0, 1.05); ax.set_ylabel("root cause hit rate"); ax.set_xlabel("retrieval scope"); ax.legend(fontsize=6)
    fig.tight_layout(); fig.savefig(out / "f_scope_models.pdf"); fig.savefig(out / "f_scope_models.png", dpi=200)


if __name__ == "__main__":
    main()
