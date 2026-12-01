"""틀린 사례 분석용 PR 뽑기. R1 모델(시간 분할 평가 세트, 5번 반복 평균 확률) 기준.
A: 머지 확률 0.95 이상인데 거절 / B: 0.20 이하인데 머지 / C: 같은 기준에서 맞힌 PR(비교용)"""
import json, os, duckdb, numpy as np, pandas as pd
from common import ROOT, RES, pq
p = pd.read_parquet(f"{ROOT}/data/predseeds_R1.parquet"); p["p"] = p[[f"p{i}" for i in range(5)]].mean(axis=1)
f = pd.read_parquet(f"{ROOT}/data/features_r0.parquet").merge(pd.read_parquet(f"{ROOT}/data/features_r1.parquet"), on="pr_id")
d = p[["pr_id", "y", "p"]].merge(f.drop(columns=["y", "created_at"]), on="pr_id")
con = duckdb.connect(); con.register("ids", d[["pr_id"]])
meta = con.sql(f"""select p.id pr_id, p.html_url, p.title, p.created_at, p.closed_at, p.merged_at, r.full_name repo
  from {pq('pull_request')} p left join {pq('repository')} r on r.id=p.repo_id semi join ids on ids.pr_id=p.id""").df()
d = d.merge(meta, on="pr_id")
groups = {"A": (d.p >= 0.95) & (d.y == 0), "B": (d.p <= 0.20) & (d.y == 1),
          "C_merge": (d.p >= 0.95) & (d.y == 1), "C_reject": (d.p <= 0.20) & (d.y == 0)}
stats = {k: int(m.sum()) for k, m in groups.items()}; stats["test_total"] = len(d)
stats.update({"A_share_of_p95": stats["A"] / (stats["A"] + stats["C_merge"]), "B_share_of_p20": stats["B"] / (stats["B"] + stats["C_reject"])})
def pick(df, n, seed):
    df = df.sample(frac=1, random_state=seed); out, rc, ac = [], {}, {}
    cap = max(4, int(np.ceil(n * 0.4)))
    for _, r in df.iterrows():
        if rc.get(r.repo, 0) >= 1 or ac.get(r.agent, 0) >= cap: continue
        out.append(r); rc[r.repo] = rc.get(r.repo, 0) + 1; ac[r.agent] = ac.get(r.agent, 0) + 1
        if len(out) == n: break
    return pd.DataFrame(out)
parts = [pick(d[groups["A"]], 20, 1).assign(group="A"), pick(d[groups["B"]], 20, 2).assign(group="B"),
         pick(d[groups["C_merge"]], 5, 3).assign(group="C"), pick(d[groups["C_reject"]], 5, 4).assign(group="C")]
s = pd.concat(parts)
s["hours_open"] = (pd.to_datetime(s.closed_at) - pd.to_datetime(s.created_at)).dt.total_seconds() / 3600
cols = ["group", "html_url", "agent", "repo", "title", "p", "y", "created_at", "hours_open", "stars", "n_files", "additions", "deletions", "has_test"]
OUT = f"{RES}/error_analysis"; os.makedirs(OUT, exist_ok=True)
s[cols].to_csv(f"{OUT}/sample.csv", index=False)
json.dump(stats, open(f"{OUT}/stats.json", "w"), indent=1)
print(stats); print(s.groupby("group").agent.value_counts().to_dict()); print(s.groupby("group").repo.nunique().to_dict(), len(s))
