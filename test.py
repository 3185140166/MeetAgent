
import json
from algorithm_lab.baselines.retrieval import dense

path = "algorithm_lab/datasets/meeting_retrieval_eval.final_100.jsonl"

with open(path, encoding="utf-8") as f:
    row = json.loads(f.readline())

q = row["question"]
user_ids = ["1006734045", "1006760747"]
relevant = set(row["relevant_chunk_ids"])

hits = dense(q, user_id=user_ids, top_k=8)

print("query:", q)
print("relevant:", relevant)
print("hit:", any(h["chunk_id"] in relevant for h in hits))

for i, h in enumerate(hits, 1):
    mark = "*" if h["chunk_id"] in relevant else " "
    print(f"{mark}{i}. score={h.get('score'):.4f} chunk={h['chunk_id']}")
    print((h.get("text") or "")[:120].replace("\n", " "))