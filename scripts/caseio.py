#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""caseio.py — shared case I/O scaffolding for the arena reading/writing skills.

Common, deterministic helpers used by every challenge runner:
  * load the official /input/case.json and discover output_contract fields
  * locate materials (PDFs, text/markdown, JSON/JATS corpora) under /input
  * run the layout-aware PDF core (scipdf_core.parse_doc) and load its outputs
  * build a honest result skeleton (case_id, status, sources, evidence,
    uncertainty, change_log, run timing) and write result.json + run.log

Honesty contract (shared by all skills):
  * never invent content; unmapped contract fields -> {"status":"requires_agent"}
  * every extracted value carries page/bbox or paragraph/source anchors
  * parse failures / unreadable material reported in status + uncertainty
"""

import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)


def _core():
    import scipdf_core as sp
    return sp


# ---------------------------------------------------------------- case input

def find_key(obj, key):
    """Depth-first search for a key anywhere in a JSON structure."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = find_key(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_key(v, key)
            if r is not None:
                return r
    return None


def contract_fields(contract):
    if contract is None:
        return []
    if isinstance(contract, dict):
        for k in ("fields", "required", "properties", "schema"):
            if k in contract and isinstance(contract[k], (dict, list)):
                return contract_fields(contract[k])
        return list(contract.keys())
    if isinstance(contract, list):
        out = []
        for x in contract:
            if isinstance(x, str):
                out.append(x)
            elif isinstance(x, dict):
                out.append(x.get("name") or x.get("field") or x.get("key"))
        return [x for x in out if x]
    return []


def load_case(case_path="/input/case.json", input_dir="/input"):
    case = {}
    note = []
    if os.path.exists(case_path):
        try:
            with open(case_path, "r", encoding="utf-8") as f:
                case = json.load(f)
            note.append("case.json loaded: keys=%s" % list(case.keys())[:24])
        except Exception as e:
            note.append("case.json unreadable: %s" % e)
    else:
        note.append("case.json not found at %s; scanning input dir" % case_path)
    case_id = case.get("case_id") or case.get("id") or os.path.basename(input_dir.rstrip("/\\"))
    contract = find_key(case, "output_contract") or find_key(case, "outputContract")
    fields = contract_fields(contract)
    note.append("output_contract fields: %s" % (fields or "(none declared)"))
    return case, case_id, fields, note


def _walk_strings(o):
    if isinstance(o, str):
        yield o
    elif isinstance(o, dict):
        for v in o.values():
            yield from _walk_strings(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk_strings(v)


def find_files(case, input_dir, exts):
    """Resolve material paths referenced in case + scan input dir for exts."""
    exts = tuple(e.lower() for e in exts)
    cands = [s for s in _walk_strings(case) if s.lower().endswith(exts)]
    resolved = []
    for c in cands:
        for base in (input_dir, os.path.dirname(os.path.abspath(c)), "."):
            p = c if os.path.isabs(c) else os.path.join(base, c)
            if os.path.exists(p):
                resolved.append(os.path.abspath(p))
                break
    on_disk = []
    for root, _d, files in os.walk(input_dir):
        for f in files:
            if f.lower().endswith(exts):
                on_disk.append(os.path.abspath(os.path.join(root, f)))
    ordered = []
    for p in resolved + sorted(on_disk):
        if p not in ordered:
            ordered.append(p)
    return ordered


def find_pdfs(case, input_dir):
    pdfs = find_files(case, input_dir, (".pdf",))
    return sorted(pdfs, key=lambda p: -os.path.getsize(p))


def read_text(path):
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def read_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------- pdf parsing

def parse_pdf(pdf, workdir, ocr_mode="auto", render_pages=1):
    sp = _core()
    outdir = os.path.join(workdir, "parse")
    summary = sp.parse_doc(pdf, outdir, ocr_mode=ocr_mode, render_pages=render_pages)
    parsed = read_json(os.path.join(outdir, "parsed.json"))
    md = read_text(os.path.join(outdir, "document.md"))
    return summary, parsed, md, outdir


def anchors_of(parsed, limit=400):
    return [{"block_id": b["id"], "kind": b["kind"], "page": b["page"],
             "bbox": b["bbox"], "line_ids": b.get("line_ids", [])[:20],
             "confidence": b.get("confidence")}
            for b in parsed.get("blocks", [])[:limit]]


def front_matter(parsed):
    out, started = [], False
    for b in parsed.get("blocks", []):
        if b["page"] != 1:
            break
        if parsed.get("title") and b["id"] == parsed["title"]["id"]:
            started = True
            continue
        if not started:
            continue
        if b["kind"] == "heading":
            break
        if b["kind"] == "paragraph":
            out.append(b)
    out.sort(key=lambda b: (b["bbox"][1], b["bbox"][0]))
    return out


def abstract_text(parsed):
    blocks = parsed.get("blocks", [])
    for i, b in enumerate(blocks):
        if b["kind"] == "heading" and re.match(r"^\s*(abstract|摘要)", b["text"], re.I):
            texts = []
            for nb in blocks[i + 1:]:
                if nb["kind"] == "heading":
                    break
                if nb["kind"] == "paragraph":
                    texts.append(nb["text"])
            if texts:
                return {"text": " ".join(texts), "page": b["page"],
                        "block_ids": [b["id"]], "method": "section_match"}
    return None


# ---------------------------------------------------------------- result I/O

def base_result(case_id, skill, version="1.0.0"):
    return {"case_id": case_id, "skill": skill, "skill_version": version,
            "status": "failed", "reasons": [], "uncertainty": [],
            "change_log": ["initial deterministic run"],
            "run": {"started_at_epoch": time.time()}}


def fill_unmapped(result, fields, mapped, instruction=None):
    """Set every contract field; unmapped -> requires_agent. Returns list."""
    requires = []
    instr = instruction or ("Fill from the parsed material with page/bbox or "
                            "paragraph/source evidence; if the material does not "
                            "report it, state not_reported. Never guess.")
    for f in fields:
        if f in mapped and mapped[f] is not None:
            result[f] = mapped[f]
        else:
            result[f] = {"status": "requires_agent", "instruction": instr}
            requires.append(f)
    result["requires_agent_fields"] = requires
    return requires


def write_result(out, result, log):
    os.makedirs(out, exist_ok=True)
    result["run"]["total_seconds"] = round(
        time.time() - result["run"]["started_at_epoch"], 3)
    with open(os.path.join(out, "result.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    with open(os.path.join(out, "run.log"), "w", encoding="utf-8") as f:
        f.write("\n".join(log) + "\n")
    print(json.dumps({"status": result["status"],
                      "requires_agent_fields": result.get("requires_agent_fields", []),
                      "out": out}, ensure_ascii=False))


def copy_artifacts(srcdir, out, names):
    import shutil
    for name in names:
        src = os.path.join(srcdir, name)
        if os.path.exists(src):
            shutil.copyfile(src, os.path.join(out, name))
    for name in os.listdir(srcdir):
        if name.endswith(".png"):
            shutil.copyfile(os.path.join(srcdir, name), os.path.join(out, name))


def render_preview(pdf, out, page=0, zoom=1.5):
    try:
        sp = _core()
        fitz = sp._fitz()
        d = fitz.open(pdf)
        pix = d[page].get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
        pix.save(os.path.join(out, "preview-page-%04d.png" % (page + 1)))
        d.close()
        return True
    except Exception:
        return False


class Logger:
    def __init__(self):
        self.t0 = time.time()
        self.lines = []

    def __call__(self, msg):
        self.lines.append("[%7.2fs] %s" % (time.time() - self.t0, msg))
