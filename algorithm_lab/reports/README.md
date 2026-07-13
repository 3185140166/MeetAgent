# Retrieval Reports

本目录保存 `algorithm_lab` 的离线检索评测结果。报告文件不影响主业务运行，只用于对比不同检索策略。

## 当前主报告

报告文件：

```text
algorithm_lab/reports/retrieval_final_150_with_llm_sparse.json
```

评测数据：

```text
algorithm_lab/datasets/meeting_retrieval_eval.final_150.jsonl
```

检索范围：

```text
--user-scope dataset
```

即按测试集里出现的全部 `user_id` 共同作为检索范围。

评测命令：

```bash
python -m algorithm_lab.runners.compare_retrieval_baselines \
  --dataset algorithm_lab/datasets/meeting_retrieval_eval.final_150.jsonl \
  --baselines bm25 llm_sparse_bm25 dense hybrid_rrf \
  --top-k 8 \
  --user-scope dataset \
  --output algorithm_lab/reports/retrieval_final_150_with_llm_sparse.json
```

## Final 150 结果
top-8
| baseline | samples | hit_rate | recall | mrr | keyword_hit_rate | avg_results |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| bm25 | 150 | 0.8000 | 0.7300 | 0.5808 | 0.6770 | 8.0000 |
| llm_sparse_bm25 | 150 | 0.7400 | 0.6656 | 0.5445 | 0.6764 | 8.0000 |
| dense | 150 | 0.7600 | 0.6989 | 0.5553 | 0.6412 | 8.0000 |
| hybrid_rrf | 150 | 0.8667 | 0.8000 | 0.6111 | 0.7120 | 8.0000 |

top-3
| baseline | samples | hit_rate | recall | mrr | keyword_hit_rate | avg_results |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| bm25 | 150 | 0.6867 | 0.5778 | 0.5600 | 0.6004 | 3.0000 |
| dense | 150 | 0.6267 | 0.5567 | 0.5344 | 0.5649 | 3.0000 |
| hybrid_rrf | 150 | 0.7000 | 0.6067 | 0.5778 | 0.6338 | 3.0000 |
(meetagent311) [chao.zhang01_sx@d6-hpc-debuggpu-002 MeetAgent]$ 
## 指标说明

- `hit_rate`：Top-K 结果中是否命中至少一个标注 `chunk_id`。
- `recall`：Top-K 找回的标注 `chunk_id` 占全部标注 `chunk_id` 的比例。多证据样本里该指标更有意义。
- `mrr`：第一个命中 chunk 的倒数排名，越高表示命中越靠前。
- `keyword_hit_rate`：Top-K 结果文本覆盖标注关键词的比例，用于观察语义/词面匹配情况。
- `avg_results`：每条样本平均返回结果数。

## 当前结论

`hybrid_rrf` 是当前最强 baseline，在 hit rate、recall、MRR 和关键词覆盖上均领先。说明 BM25 与 dense 检索存在互补关系：BM25 对实体、术语和原文词面更稳，dense 能补充部分语义召回，RRF 融合后整体效果最好。

`llm_sparse_bm25` 低于普通 BM25，说明当前 LLM 抽取关键词不一定比原始 query 的分词结果更适合 SQLite FTS。后续如果继续优化，应重点检查 LLM 关键词是否过窄、遗漏原 query 中的关键实体，或是否需要保留原 query 词与 LLM 关键词的并集。

`dense` 单独效果接近但未超过 BM25。会议 chunk 较长且口语噪声较多，一个向量表达整段内容时容易被稀释。后续可以尝试更小粒度的 dense retrieval chunk，再映射回原始 `chunk_id`。

## 后续建议

建议补跑 Top-3 和 Top-5，对比各方法在更小召回窗口下的稳定性：

```bash
python -m algorithm_lab.runners.compare_retrieval_baselines \
  --dataset algorithm_lab/datasets/meeting_retrieval_eval.final_150.jsonl \
  --baselines bm25 dense hybrid_rrf \
  --top-k 3 \
  --user-scope dataset \
  --output algorithm_lab/reports/retrieval_final_150_top3.json
```

```bash
python -m algorithm_lab.runners.compare_retrieval_baselines \
  --dataset algorithm_lab/datasets/meeting_retrieval_eval.final_150.jsonl \
  --baselines bm25 dense hybrid_rrf \
  --top-k 5 \
  --user-scope dataset \
  --output algorithm_lab/reports/retrieval_final_150_top5.json
```
