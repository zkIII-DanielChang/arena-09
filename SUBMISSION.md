# SUBMISSION — 阅读14｜微型出版物 Nanopublication（scipdf-nanopub）

## 好任务：解决什么真实问题

科研结论进入知识库时最常见的失真，不是"没提取"，而是**提取成了一坨不可验证的话**：
整段摘要塞进一个"断言"字段；条件被丢掉（"在 II 期患者中降低 30%"变成"降低肿瘤"）；
引文看着像原文其实原文没有；关系类型随手写（相关性写成因果）；来源缺作者年份 DOI，
他人无法回到原文。这样的"知识单元"无法被下游程序消费，也无法被复核。

本题值得做，是因为它把"知识结构化"从主观整理，拉回到四个**可机械核验**的性质：
**拆得细**（单一可证伪三元组 + 条件保留）、**对得上**（引文真实存在且位置一致）、
**追得回**（论文/作者/年份/版本/DOI/sha256 链路完整）、
**读得懂**（标准 TriG，下游 RDF 工具零清洗直接解析）。

## 好作品：方案怎么用

`scipdf-nanopub` 采用"确定性脚手架 + Agent 语义拆分"两层：

- **确定性层**（`nanopub_core.py` + `scipdf_core.py` + `caseio.py`）：
  版面解析 PDF → 抽取来源元数据（标题/作者/年份/版本/DOI/sha256，缺失标 `not_reported`）
  → 结论类候选段落评分排序（带 block_id/page/bbox）→ 给出字段骨架与 14 项受控关系词表
  → 核验（粒度/过宽/复合/因果越权/关系词表/引文真实性/位置一致/证据类型/来源缺口/
  标识符重复/置信度完整）→ 导出标准 TriG。
- **Agent 层**：把候选段落拆成单一可独立判真假的断言，保留 conditions/qualifiers，
  绑定**最小充分**证据 quote 与真实位置，区分 direct/inferred（间接须给 basis），
  填来源与置信度依据。绝不编造引文、DOI、作者、年份。
- **入口**：`scripts/run_case.py` 读 `/input/case.json`，映射全部 `output_contract`
  字段，写 `/app/output/result.json` + `verify_report.json` + `nanopubs.trig`。
  未拆断言时诚实标 `requires_agent`（status=partial）；读不出标 `unreadable/not_reported`。

关键流程：prepare（元数据+候选+模板）→ Agent 拆断言绑证据 → verify（自检）→ export（TriG）→ 交付。
适用条件：有 PDF 或纯文本材料、需把结论转成可追溯可机读知识单元的任务。
输入输出、字段字典、受控词表、拆解与证据判据、导出协议、限制与自查见
`SKILL.md` 与 `references/method.md`；最小调用示例见 `examples/minimal.md`（标明为示例）。

## 好效果：有无对比，效果如何

- **本地自测**：`nanopub_core.py selftest` **14/14 通过**（元数据抽取、候选排序、
  受控词表、忠实断言通过、坏关系/假引文/过宽/复合/来源缺口/重复标识检出、TriG 图与关系）。
- **端到端实测**（合成英文论文，标明为示例）：来源元数据正确抽出标题/作者/年份 2020/
  DOI `10.1234/example.2020.001`；5 个候选段落定位到 block 与页；忠实断言核验
  `summary.pass=true`（1/1 ok，0 缺陷）。对同一产物人为篡改（改关系为词表外、
  statement 改成全称+并列、清空条件、换成原文没有的引文、删 DOI、复制同 id）后，
  准确报出 6 类缺陷：`relation_not_in_vocabulary / assertion_over_broad /
  assertion_compound / evidence_quote_not_in_source / provenance_field_missing /
  identifier_duplicate`，`pass=false`，且每条定位到具体 nanopub id。
- **导出可用性经真实解析器验证**：修正了嵌套命名图（非合法 TriG）的写法后，
  用 **rdflib 7.6.0** 实测解析通过——22 个四元组，断言命名图 6 条三元组、
  默认图 16 条（头部 + provenance），`np:hasAssertion`/`np:hasProvenance` 链路可走通。
  这直接对应"读得懂：下游程序直接解析而不需要人工清洗"。
  rdflib 仅用于本地验证，**不是运行依赖**，Skill 运行只需 Python 标准库（PDF 另需 pymupdf）。
- **与基础 Agent 的公平对照**：由平台在 3 个固定案例上以相同输入运行基础 Agent 与
  Skill Agent 对照生成；本作品不预填、不伪造评测分数，正式得分以平台 human_review
  与对照记录为准。

## 诚实与边界

- 粒度/过宽/复合判据为词表与正则启发式，隐性并列（如分号）可能漏检，
  以 `needs_review` 提示人工复核；语义忠实最终由 Agent 与人工把关。
- 证据"最小充分"的语义判断由 Agent 做；脚本保证引文真实存在于原文且位置一致。
- 图表内数据未进入文本层时无法绑定证据，在 `uncertainty` 如实说明。
- 扫描件走 OCR，仍读不出标 `unreadable`；来源缺失标 `not_reported`，不猜测补齐。

## 资源清单

- `SKILL.md`（用途/触发/输入输出/流程/异常/限制/自查）
- `scripts/nanopub_core.py`、`scripts/run_case.py`、`scripts/caseio.py`、`scripts/scipdf_core.py`
- `references/method.md`（流水线、字段字典、受控词表、判据、导出协议、限制）
- `examples/minimal.md`（最小调用示例，标明为示例）
- 依赖：Python3 标准库 + pymupdf（PDF）+ 可选 tesseract（OCR）；无网络、无模型调用。
- 版本：`scipdf-nanopub/v1`，TOOL_VERSION 1.0.0。
