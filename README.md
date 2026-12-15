# scipdf-nanopub — 微型出版物 Skill（断言拆解 · 证据绑定 · 来源追溯 · 机器可读）

把论文关键结论拆成**一条条可独立判断真假的科研断言**：确定性脚本负责来源元数据、
候选段落、受控关系词表、质量核验与 TriG 导出，LLM Agent 负责拆断言、绑证据，
共同保证 **拆得细、对得上、追得回、读得懂**。

Agentic Science Playground 题目「阅读14｜微型出版物（Nanopublication）」（product-arena-09-0e8befd4）参赛作品。

## 仓库内容

| 文件 | 说明 |
|---|---|
| `SKILL.md` | Skill 本体：触发条件、调用流程、输入输出契约、异常处理 |
| `scripts/nanopub_core.py` | 确定性核心：`prepare` / `verify` / `export` / `selftest` |
| `scripts/run_case.py` | 案例入口：装载材料 → 映射 output_contract → 写 result.json |
| `scripts/caseio.py` | 九题共用案例 I/O 底座 |
| `scripts/scipdf_core.py` | PDF 版面解析核心（可选依赖 pymupdf） |
| `references/method.md` | 方法说明、受控词表与自查清单 |
| `examples/minimal.md` | 最小调用示例（示意输出，已标明为示例） |
| `SUBMISSION.md` | 提交说明与文件清单 |

## 快速开始

```bash
python scripts/nanopub_core.py selftest   # 14 项合成断言自检
```

完整调用步骤（prepare → Agent 拆断言绑证据 → verify → export JSON/TriG → result.json）见 `SKILL.md`。

## 依赖

Python 3.10+ 标准库即可运行纯文本材料；PDF 材料解析另需 `pymupdf`
（OCR 可选 Tesseract）。无网络调用、无模型调用、无预制答案。
