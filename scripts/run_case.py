#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""run_case.py — execute the scipdf-nanopub skill on one official case.

Pipeline (deterministic parts here; assertion splitting is agent work):
  1. prepare: parse material -> source metadata + candidate paragraphs + template
  2. map every output_contract field; assertion fields -> requires_agent
  3. if nanopubs.json exists in work dir (agent produced it), verify granularity/
     evidence/relation/provenance and export TriG + attach report

Usage:
  python3 scripts/run_case.py [--case /input/case.json] [--input-dir /input]
                              [--work /app/work] [--out /app/output]
"""

import argparse
import json
import os
import shutil
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import caseio  # noqa: E402
import nanopub_core as npc  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", default="/input/case.json")
    ap.add_argument("--input-dir", default="/input")
    ap.add_argument("--work", default="/app/work")
    ap.add_argument("--out", default="/app/output")
    args = ap.parse_args()
    os.makedirs(args.work, exist_ok=True)
    os.makedirs(args.out, exist_ok=True)
    log = caseio.Logger()
    case, case_id, fields, notes = caseio.load_case(args.case, args.input_dir)
    for n in notes:
        log(n)
    result = caseio.base_result(case_id, "scipdf-nanopub", npc.TOOL_VERSION)

    class A:
        pass
    pa = A()
    pa.case, pa.input_dir, pa.work = args.case, args.input_dir, args.work
    try:
        npc.cmd_prepare(pa)
    except Exception as e:
        log("prepare crashed: %s" % e)
        log(traceback.format_exc())
        result["reasons"].append("prepare exception: %s" % e)
        caseio.fill_unmapped(result, fields, {})
        caseio.write_result(args.out, result, log.lines)
        return 1
    prep_path = os.path.join(args.work, "nanopub_prepare.json")
    if not os.path.exists(prep_path):
        result["reasons"].append("no candidates; material missing or unreadable")
        result["uncertainty"].append({"issue": "material_missing"})
        caseio.fill_unmapped(result, fields, {})
        caseio.write_result(args.out, result, log.lines)
        return 1
    prep = caseio.read_json(prep_path)
    meta, cands, tmpl = prep["source_meta"], prep["candidates"], prep["template"]
    log("prepared %d candidates" % len(cands))
    result["sources"] = [meta]
    result["status"] = "partial"
    result["reasons"] = ["deterministic preparation ready; assertions require agent"]

    np_path = os.path.join(args.work, "nanopubs.json")
    verify_report = None
    nps = None
    parsed_path = os.path.join(args.work, "parse", "parsed.json")
    parsed = caseio.read_json(parsed_path) if os.path.exists(parsed_path) else None
    if os.path.exists(np_path):
        nps = caseio.read_json(np_path)
        if isinstance(nps, dict):
            nps = nps.get("nanopubs", [])
        verify_report = npc.verify_nanopubs(nps, parsed, meta)
        verify_report["case_id"] = case_id
        with open(os.path.join(args.out, "verify_report.json"), "w", encoding="utf-8") as f:
            json.dump(verify_report, f, ensure_ascii=False, indent=1)
        with open(os.path.join(args.out, "nanopubs.trig"), "w", encoding="utf-8") as f:
            f.write(npc.to_trig(nps))
        log("verify: %s" % json.dumps(verify_report["summary"], ensure_ascii=False))
        result["status"] = "success" if verify_report["summary"]["pass"] else "partial"
        result["change_log"].append("agent nanopubs verified + TriG exported")
    else:
        log("nanopubs.json not present; assertion fields marked requires_agent")

    mapped = {}
    for f in fields:
        n = f.lower()
        if n in ("case_id", "caseid", "id"):
            mapped[f] = case_id
        elif "nanopub" in n or "assertion" in n or "断言" in f or "claim" in n:
            mapped[f] = ({"nanopubs": nps, "verify_summary": verify_report["summary"]}
                         if nps is not None else
                         {"status": "requires_agent",
                          "instruction": "Split candidates into single falsifiable assertions "
                                         "per template; bind minimal evidence + provenance; "
                                         "write work/nanopubs.json."})
        elif "relation" in n or "关系" in f or "vocab" in n or "词表" in f:
            mapped[f] = npc.RELATION_VOCAB
        elif "evidence" in n or "证据" in f or "quote" in n:
            mapped[f] = ([np.get("evidence") for np in nps] if nps is not None
                         else {"status": "requires_agent",
                               "instruction": "Bind minimal sufficient quote + block_id/page/bbox."})
        elif "provenance" in n or "source" in n or "来源" in f or "metadata" in n or "元数据" in f:
            mapped[f] = meta
        elif "verif" in n or "check" in n or "核验" in f or "quality" in n or "质量" in f:
            mapped[f] = verify_report or {"status": "requires_agent",
                                          "instruction": "Run verify after writing nanopubs."}
        elif "export" in n or "trig" in n or "rdf" in n or "导出" in f or "serial" in n:
            mapped[f] = ({"format": "trig", "file": "nanopubs.trig"} if nps is not None
                         else {"status": "requires_agent"})
        elif "template" in n or "plan" in n or "模板" in f or "流程" in f:
            mapped[f] = tmpl
        elif "candidate" in n or "paragraph" in n or "候选" in f or "段落" in f:
            mapped[f] = cands
        elif "uncertaint" in n or "limitation" in n or "不确定" in f:
            mapped[f] = result["uncertainty"]
        elif "status" in n:
            mapped[f] = result["status"]
    caseio.fill_unmapped(result, fields, mapped)
    if not fields:
        result["source_meta"] = meta
        result["candidates"] = cands
        result["template"] = tmpl
        result["note"] = "case declared no output_contract; default structure provided"
    for name in ("nanopub_prepare.json", "prepare.log"):
        src = os.path.join(args.work, name)
        if os.path.exists(src):
            shutil.copyfile(src, os.path.join(args.out, name))
    caseio.write_result(args.out, result, log.lines)
    return 0


if __name__ == "__main__":
    sys.exit(main())
