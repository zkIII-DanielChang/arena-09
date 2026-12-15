# 最小调用示例（**示例，非正式案例结果**）

以下输入为**合成论文**，仅用于说明接口与完整流程；不代表平台固定案例，
也不预填任何评测分数。

## 1. 输入

`/input/case.json`：

```json
{
  "case_id": "synthetic-arena09-demo",
  "task": "Split conclusions into nanopublications with evidence and provenance.",
  "materials": ["synthetic_paper.pdf"],
  "output_contract": {"fields": ["nanopubs", "relation_vocabulary", "provenance", "verify_report", "export"]}
}
```

合成论文正文（4 节，1 页；PDF metadata: title/author/creationDate=2020）：

```
3. Results
Compound X reduces tumor size by 30 % in patients with stage II cancer (p < 0.05).
4. Conclusion
Compound X is effective under the studied conditions. DOI 10.1234/example.2020.001
```

## 2. 调用

```bash
# 第一步：解析 + 来源元数据 + 候选段落 + 模板（断言字段标 requires_agent）
python3 scripts/run_case.py --case /input/case.json --input-dir /input \
        --work /app/work --out /app/output

# 第二步：Agent 依据候选拆断言、绑证据，写 /app/work/nanopubs.json（见下）

# 第三步：再跑一次同一命令 → 自动核验 + 导出 TriG
python3 scripts/run_case.py --case /input/case.json --input-dir /input \
        --work /app/work --out /app/output

# 也可单独核验/导出
python3 scripts/nanopub_core.py verify --nanopubs /app/work/nanopubs.json \
        --parsed /app/work/parse/parsed.json --out /app/output/verify_report.json
python3 scripts/nanopub_core.py export --nanopubs /app/work/nanopubs.json \
        --out /app/output/nanopubs.trig
```

第一步实测输出（示例）：

```
META: title="Compound X Inhibits Tumor Growth in Stage II Cancer"
      authors="Doe J; Smith A" year="2020" version="PDF 1.7"
      doi="10.1234/example.2020.001" extraction_method="pdf_metadata+front_matter"
CANDIDATES: 5
```

## 3. Agent 产物 `/app/work/nanopubs.json`（示例）

```json
{"nanopubs": [{
  "id": "np-001",
  "assertion": {
    "subject": "Compound X", "relation": "decreases", "object": "tumor size",
    "conditions": ["patients with stage II cancer"],
    "qualifiers": ["by 30 %"],
    "statement": "Compound X reduces tumor size by 30 % in patients with stage II cancer.",
    "falsifiable": true
  },
  "evidence": {
    "quote": "Compound X reduces tumor size by 30 % in patients with stage II cancer",
    "block_id": "<候选中的真实 block_id>", "page": 1, "bbox": [50, 200, 545, 230],
    "type": "direct", "minimal_sufficient": true
  },
  "provenance": {"title": "Compound X Inhibits Tumor Growth in Stage II Cancer",
                 "authors": "Doe J; Smith A", "year": "2020", "version": "PDF 1.7",
                 "doi": "10.1234/example.2020.001", "source_sha256": "<实测值>"},
  "confidence": {"level": "high", "basis": "direct quote with p < 0.05"}
}]}
```

注意：条件「patients with stage II cancer」与幅度「by 30 %」被保留在
conditions/qualifiers，而不是只留在句子里——这是"拆得细"的关键。

## 4. 示意输出

`/app/output/verify_report.json`（示例，实测值）：

```json
{"summary": {"total": 1, "ok": 1, "needs_review": 0, "issue_count": 0, "pass": true}}
```

`/app/output/nanopubs.trig`（示例片段，标准 TriG，rdflib 可解析）：

```turtle
@prefix np: <http://www.nanopub.org/nschema#> .
@prefix ex: <http://example.org/vocab#> .

<http://example.org/np/np-001> {
  <http://example.org/np/np-001#assertion> ex:subject "Compound X" ;
    ex:relation "decreases" ;
    ex:object "tumor size" ;
    ex:condition "patients with stage II cancer" ;
    ex:qualifier "by 30 %" ;
    ex:statement "Compound X reduces tumor size by 30 % in patients with stage II cancer." .
}

<http://example.org/np/np-001> a np:Nanopublication ;
  np:hasAssertion <http://example.org/np/np-001#assertion> ;
  np:hasProvenance <http://example.org/np/np-001#provenance> .
```

## 5. 缺陷检出示例（同一产物人为篡改后）

把 relation 改成 `magic_relation`、statement 改成
"always cures all cancers and also prevents recurrence"、清空 conditions、
quote 换成原文没有的句子、删掉 doi、再复制一条同 id：

```
CORRUPT TYPES: ['assertion_compound', 'assertion_over_broad',
 'evidence_quote_not_in_source', 'identifier_duplicate',
 'provenance_field_missing', 'relation_not_in_vocabulary']
summary.pass = false
```

六类缺陷全部定位到具体 nanopub id 与判定字段。

## 6. 自查

```bash
python3 scripts/nanopub_core.py selftest    # 14/14 PASS（示例环境实测）
```
