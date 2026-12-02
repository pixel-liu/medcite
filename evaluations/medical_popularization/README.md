# 中文科普检索评估集

运行以下命令生成语料和带稳定证据片段 ID 的题集。

```powershell
.\.venv\Scripts\python.exe -m scripts.build_medical_popularization_evaluation
.\.venv\Scripts\python.exe -m scripts.evaluate --mode retrieval --corpus evaluations/medical_popularization/corpus.json --cases evaluations/medical_popularization/cases.json
```

题目定义位于 `evaluations/medical_popularization_cases.json`。构建脚本从 `corpus/medical_popularization/manifest.json` 和原始 Markdown 读取资料，再按当前切片规则定位每个原文摘录。生成的 `expected_chunk_ids` 随切片实现和原文变化而更新，评估可以发现文档命中却没有命中对应证据片段的回归。

本集仅用于本地检索回归。资料源自美国 FDA 和 CDC，面向美国读者，所有资料和题目均为 `pending` 医学审核。请在专业审核完成前避免运行真实回答评估或将其用于面向用户的医疗结论。

## 留出集与检索对照

留出集包含 15 个独立问题，覆盖口语改写、多资料综合、版本冲突和需要拒答的场景。版本冲突使用两份明确标记的合成导出规则。空证据的拒答用例不纳入召回分母。生成留出集并比较三种检索策略：

```powershell
.\.venv\Scripts\python.exe -m scripts.build_medical_popularization_evaluation --holdout --output-dir .pytest_cache/medcite-holdout
.\.venv\Scripts\python.exe -m pip install -e ".[semantic]"
.\.venv\Scripts\python.exe -m scripts.evaluate --compare-retrieval --top-k 5 --corpus .pytest_cache/medcite-holdout/corpus.json --cases .pytest_cache/medcite-holdout/cases.json
```

对照报告使用相同语料、题目、切片参数、过滤条件和 Top K，记录文档与片段 Recall@K、热态查询 P95 延迟、未完整命中题号及过滤越界数。P95 不计入文档入库和模型预热。向量模型首次执行可能下载权重，推理在本机完成。对照模式在任一语义模型失败时退出，以免将回退后的词法结果计作向量或重排结果。

2026-12-01 在本机 CPU 上比较了 15 道题，其中 13 道有召回目标。三种策略的文档 Recall@5 均为 100%，过滤越界均为 0。

| 策略 | 证据片段 Recall@5 | 查询 P95 |
| --- | ---: | ---: |
| 词法融合 | 76.9% | 12.7 ms |
| 词法与向量 | 88.5% | 33.4 ms |
| 词法与向量，再重排 | 88.5% | 34.9 s |

混合检索后，`holdout-007` 和 `holdout-013` 仍未完整命中所需片段。重排在本次对照中未提高 Recall@5，适合继续作为可选策略。后台「检索与回答评估」可打开这次报告。[对照原始报告](../results/retrieval-comparison-20261201-224654/report.json)
