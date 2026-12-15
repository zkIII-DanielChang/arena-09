---
name: scipdf-nanopub
description: >-
  Assertion-level nanopublications with evidence binding and provenance. Splits
  paper conclusions into single, independently falsifiable assertions (keeping
  conditions/qualifiers), binds each to a minimal sufficient evidence quote at a
  real source location (direct vs inferred), records paper/authors/year/version/
  DOI provenance, maps relations to a controlled vocabulary, runs quality checks
  (over-broad / insufficient evidence / wrong relation / missing source / duplicate
  id), and exports machine-readable JSON + TriG. Use when turning key conclusions
  of a real paper into traceable, machine-readable knowledge units rather than
  stuffing a whole paragraph into one "assertion" field.
---

# scipdf-nanopub — 微型出版物（断言拆解 · 证据绑定 · 来源追溯 · 机器可读）

把论文关键结论拆成**一条条可独立判断真假的科研断言**，为每条绑定最小证据片段与
来源，输出可被下游程序直接解析的结构。确定性脚本负责"来源元数据、候选段落、
受控词表、质量核验、TriG 导出"，LLM Agent 负责"拆断言、绑证据"；保证四个性质：
**拆得细、对得上、追得回、读得懂**。

## 何时触发
- 需要把段落结论拆成单一可验证断言，保留条件与限定，处理并列/因果复合句。
- 需要为每条断言关联最小充分证据片段与原文位置，区分直接证据与间接推论。
- 需要记录论文/作者/年份/版本/DOI/标识符，支持回溯与去重。
- 需要检测断言过宽、证据不足、关系类型错误、主体混淆、来源缺失。
- 需要符合约定字段与序列化形态（JSON/TriG）的机器可读导出。

## 输入
- `/input/case.json`：case_id、任务说明、output_contract、材料引用。
- `/input/` 实际材料：PDF（优先）或 .md/.txt/.tex。

## 输出（`/app/output/`）
- `result.json`：全部 output_contract 字段 + case_id + 诚实 status/sources/uncertainty/change_log。
- `nanopub_prepare.json`：来源元数据 + 候选段落（带 block_id/page/bbox/评分）+ 模板与受控词表。
- `verify_report.json`：逐条断言的粒度/证据/关系/来源/标识符/置信度核验。
- `nanopubs.trig`：TriG 风格 RDF 导出（每条断言一个命名图，含 assertion/evidence/provenance）。

## 调用流程（Agent 按此执行）
1. **准备**：`python3 scripts/run_case.py --case /input/case.json --input-dir /input
   --work /app/work --out /app/output`
   抽取来源元数据（标题/作者/年份/版本/DOI，缺失标 not_reported）、候选段落、
   nanopub 模板与受控关系词表。断言字段标 requires_agent，status=partial。
2. **拆断言**：Agent 把候选段落拆成**单一、可独立判真假**的断言，每条含
   subject/relation/object + conditions/qualifiers + statement；保留条件限定，
   复合句拆成多条。relation **必须**取自受控词表（increases/decreases/causes/
   correlates_with/inhibits/activates/part_of/is_a/measured_by/compared_to/
   has_property/located_in/precedes/associated_with）。
3. **绑证据与来源**：每条断言绑定**最小充分**证据 quote + 真实 block_id/page/bbox
   （纯文本用 char_span）；标 evidence.type=direct/inferred（间接须给 basis）；
   填 provenance（论文/作者/年份/版本/DOI）与 confidence（level+basis）。
   写入 `/app/work/nanopubs.json`：`{"nanopubs":[{id,assertion,evidence,provenance,confidence}]}`。
4. **核验**：再运行 run_case.py（检测到 nanopubs.json 自动核验并导出 TriG），或
   `python3 scripts/nanopub_core.py verify --nanopubs work/nanopubs.json
   --parsed work/parse/parsed.json --out output/verify_report.json`。
   summary.pass 为真表示无缺陷。
5. **导出/交付**：`nanopub_core.py export --nanopubs nanopubs.json --out nanopubs.trig`；
   result.json 汇总断言、词表、来源、核验报告与导出文件。

## 关键方法
- **粒度判据**：缺 subject/object 报 assertion_incomplete；全称量词（all/always/所有）
  无条件报 assertion_over_broad；≥2 并列连词报 assertion_compound（提示拆分）。
- **证据对齐**：quote 须能在所属 block 原文中找到（空白归一化），否则
  evidence_quote_not_in_source；block 不存在报 evidence_block_unknown；页不符报
  evidence_page_mismatch；间接证据无 basis 报 inferred_evidence_no_basis。
- **关系受控**：relation 不在词表报 relation_not_in_vocabulary；因果类关系仅间接证据
  且无 basis 报 causal_claim_unsupported。
- **来源链路**：title/authors/year/doi 缺失报 provenance_field_missing；标识符重复报
  identifier_duplicate；置信度缺 level/basis 报 confidence_incomplete。
- **机器可读**：to_trig 输出命名图 RDF（np:hasAssertion/hasProvenance + ex: 三元组），
  下游 RDF 工具可直接解析。

## 异常与诚实处理
- 无材料/解析失败：status=failed/partial，uncertainty 记 material_missing。
- 扫描件无文字层：scipdf_core 走 OCR；仍读不出标 unreadable。
- 证据跨图表/找不到支撑片段/断言与证据冲突/字段缺失：在核验与 uncertainty 如实说明。
- 来源元数据缺失标 not_reported，绝不伪造 DOI/作者/年份。

## 依赖与限制
- Python3 标准库；PDF 需 pymupdf（可选 tesseract OCR）。无网络、无模型调用。
- 粒度/过宽/复合为启发式判据，最终拆分与语义忠实由 Agent 与人工把关。
- 证据最小充分性由 Agent 判定；脚本校验 quote 真实存在于原文与位置一致。

## 自查
`python3 scripts/nanopub_core.py selftest`（14 项断言：元数据/候选排序/词表/忠实断言通过/
坏关系/假证据/过宽/复合/来源缺口/重复标识/TriG 图与关系）。
