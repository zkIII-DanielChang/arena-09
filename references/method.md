# 方法与数据协议 — scipdf-nanopub v1.0.0

schema: `scipdf-nanopub/v1`。确定性脚本负责可机械判定的部分（来源元数据、候选定位、
受控词表、质量核验、RDF 导出），LLM Agent 负责语义拆分与证据判定。二者边界清晰，
差异可机械度量。

## 1. 处理流水线

```
PDF/文本材料
  └─ scipdf_core.parse_doc → parsed.json（blocks: id/kind/page/bbox/section_path/text）
      ├─ extract_source_meta   → 论文/作者/年份/版本/DOI/sha256（缺失 not_reported）
      ├─ candidate_paragraphs  → 结论类候选段落（评分排序 + block_id/page/bbox）
      └─ nanopub_template      → 字段骨架 + 受控关系词表 + 拆解规则
            └─ [Agent] 拆断言 / 绑最小证据 / 填来源与置信度 → work/nanopubs.json
                  └─ verify_nanopubs → verify_report.json（逐条 + 汇总 pass）
                        └─ to_trig → nanopubs.trig（标准 TriG，可直接被 RDF 工具解析）
```

## 2. 字段字典（每条 nanopub）

| 字段 | 类型 | 含义与约束 |
|-|-|-|
| `id` | string | 本批次内唯一标识（如 `np-001`）；重复报 `identifier_duplicate` |
| `assertion.subject` | string | 断言主体（药物/方法/变量），不可为空 |
| `assertion.relation` | string | **必须**取自受控词表，见 §3 |
| `assertion.object` | string | 断言客体（指标/现象/实体），不可为空 |
| `assertion.conditions` | string[] | 成立条件（人群/剂量/温度/前提），来自原文限定 |
| `assertion.qualifiers` | string[] | 程度与范围限定（幅度、区间、统计显著性） |
| `assertion.statement` | string | 单句自然语言断言，须可独立判真假 |
| `assertion.falsifiable` | bool | 是否可证伪；模板默认 true |
| `evidence.quote` | string | **最小充分**原文片段，须能在所属 block 中找到 |
| `evidence.block_id` | string | parsed.json 中真实块 id（纯文本材料可为 null） |
| `evidence.page` | int | 原文页码，须与 block 所属页一致 |
| `evidence.bbox` | number[4] | 版面坐标，供人工回原文核对 |
| `evidence.char_span` | int[2] | 纯文本材料的字符区间（替代 page/bbox） |
| `evidence.type` | enum | `direct`（原文直述）/ `inferred`（间接推论） |
| `evidence.minimal_sufficient` | bool | 是否已裁到最小充分片段 |
| `provenance.*` | object | title/authors/year/version/doi/source_sha256/page_count/extraction_method |
| `confidence.level` | string | 置信度等级（如 high/medium/low） |
| `confidence.basis` | string | 置信依据（证据类型、统计量、样本条件） |

`provenance` 缺失项写 `not_reported`，**不得**猜测 DOI、作者或年份。

## 3. 受控关系词表（14 项）

| relation | 定义 |
|-|-|
| `increases` | 主体使客体升高/增多 |
| `decreases` | 主体使客体降低/减少 |
| `causes` | 主体导致客体发生（因果） |
| `correlates_with` | 主体与客体相关（非因果） |
| `associated_with` | 主体与客体存在关联 |
| `inhibits` | 主体抑制客体 |
| `activates` | 主体激活客体 |
| `part_of` | 主体是客体的一部分 |
| `is_a` | 主体是客体的一种（类型） |
| `measured_by` | 主体由客体测量 |
| `compared_to` | 主体相对客体的比较 |
| `has_property` | 主体具有某属性/数值 |
| `located_in` | 主体位于客体 |
| `precedes` | 主体先于客体 |

**方向约定**：永远是 subject → object。"A 抑制 B" 写 `A inhibits B`，不得反向。
相关性证据不得升级为 `causes`；因果类关系若只有间接证据，须给出 `basis`，
否则报 `causal_claim_unsupported`。

## 4. 拆解判据（拆得细）

1. 一条断言只含一个 subject–relation–object 三元组。
2. 并列复合句（and / also / both / 并且 / 同时 / 不仅…还）拆成多条；
   ≥2 个并列连接词触发 `assertion_compound` 提示。
3. 因果复合句（because / therefore / 导致 / 从而）拆成"因"与"果"两条，
   或保留单条但 relation 用 `causes` 且证据须直接支撑因果。
4. 全称量词（all / always / every / 所有 / 任何）若无 conditions，
   报 `assertion_over_broad`——原文条件被丢掉即为过宽。
5. 缺 subject 或 object 报 `assertion_incomplete`。
6. 条件与限定**留在断言上**，不要只写在 statement 里：conditions/qualifiers
   是机器可查询字段，丢失即无法做条件化比较。

## 5. 证据判据（对得上）

- quote 与 block 原文做空白归一化后做子串匹配；不匹配报
  `evidence_quote_not_in_source`（防止编造引文）。
- block_id 不在 parsed.json 中报 `evidence_block_unknown`。
- page 与 block 实际页不符报 `evidence_page_mismatch`。
- 位置全缺（无 block_id/page/bbox 且无 char_span）报 `evidence_location_missing`。
- `type=inferred` 必须给 basis，否则报 `inferred_evidence_no_basis`。
- 最小充分性：只保留支撑该断言所需的最短连续片段；整段搬运虽能过匹配，
  但 `minimal_sufficient=false` 提示需要裁剪。

## 6. 来源与置信（追得回）

`extract_source_meta` 的来源优先级：
parsed.title → PDF metadata.title；authors 取 metadata.author；
year 从 creationDate/modDate 提取四位年份；doi 从前 12 个块正则匹配
`10.\d{4,9}/...`；version 取 PDF format；另记 source_sha256 与 page_count，
用于版本固定与去重。任一缺失 → `not_reported`。

title/authors/year/doi 缺失报 `provenance_field_missing`；
confidence 缺 level 或 basis 报 `confidence_incomplete`。

## 7. 导出协议（读得懂）

`to_trig` 输出**标准 TriG**：
- 每条 nanopub 一个命名图 `<base/{id}>`，图内是该断言的三元组
  （subject/relation/object/condition/qualifier/statement）。
- nanopub 头部（`a np:Nanopublication`、`np:hasAssertion`、`np:hasProvenance`）
  与 provenance 实体（dc:title/dc:creator/dc:date/ex:doi/ex:evidenceQuote/
  ex:evidenceBlock/ex:page/ex:confidence*）写在默认图。
- **不嵌套图块**：嵌套命名图不是合法 TriG，会被 RDF 解析器拒绝。
- 已用 rdflib 7.6.0 实测解析通过（22 个四元组；断言图 6 条三元组，默认图 16 条）。
  注：rdflib 仅用于本地验证，**不是 Skill 运行依赖**，运行时只需标准库。

JSON 侧 `result.json` 同时给出 nanopubs 数组、relation_vocabulary、provenance、
verify_report 与 export 指针，便于不解析 RDF 的下游直接消费。

## 8. 核验问题类型一览

`assertion_incomplete` / `assertion_over_broad` / `assertion_compound` /
`causal_claim_unsupported` / `relation_missing` / `relation_not_in_vocabulary` /
`evidence_missing` / `evidence_block_unknown` / `evidence_quote_not_in_source` /
`evidence_page_mismatch` / `evidence_location_missing` / `evidence_type_invalid` /
`inferred_evidence_no_basis` / `provenance_field_missing` / `identifier_missing` /
`identifier_duplicate` / `confidence_incomplete`。

每条 issue 带 `nanopub_id` 与判定依据字段；`per_nanopub[].status` 为 ok/needs_review；
`summary.pass` 仅当条数 >0 且零缺陷时为真。

## 9. 限制

- 粒度/过宽/复合为词表与正则启发式，可能漏检隐性并列（如分号并列），
  以 needs_review 提示人工复核；最终语义忠实由 Agent 与人工把关。
- 证据"最小充分"的语义判断由 Agent 做；脚本只保证引文真实存在与位置一致。
- 图表内数据若未进入文本层，脚本无法绑定，须标 uncertainty 并可渲染页面图人工核对。
- 扫描件走 OCR；仍读不出标 unreadable，不猜测补齐。
