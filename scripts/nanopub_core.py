#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""nanopub_core.py — assertion-level nanopublications with evidence & provenance.

Part of the `scipdf-nanopub` skill (Reading 14 / Nanopublication).
Python stdlib only (+ optional scipdf_core for PDF layout parsing).
No network, no model calls. The LLM agent splits assertions and binds evidence;
this core guarantees the four challenge properties mechanically:

  拆得细  single falsifiable assertions; compound/over-broad claims flagged
  对得上  each assertion bound to a minimal evidence quote + real source location;
          direct vs inferred evidence distinguished; quote fidelity checked
  追得回  assertion -> evidence -> paper/authors/year/version/DOI chain complete
  读得懂  controlled relation vocabulary + machine-readable JSON / TriG export

Subcommands:
  prepare   material -> source metadata + candidate paragraphs + nanopub template
  verify    nanopubs.json + parsed -> verify_report.json (granularity/evidence/
            relation/source/identifier checks)
  export    nanopubs.json -> nanopubs.trig (TriG-style RDF, parseable downstream)
  selftest  synthetic assertions
"""

import argparse
import json
import os
import re
import sys

SCHEMA = "scipdf-nanopub/v1"
TOOL_VERSION = "1.0.0"
HERE = os.path.dirname(os.path.abspath(__file__))

# controlled relation vocabulary (relation type -> definition)
RELATION_VOCAB = {
    "increases": "主体使客体升高/增多",
    "decreases": "主体使客体降低/减少",
    "causes": "主体导致客体发生（因果）",
    "correlates_with": "主体与客体相关（非因果）",
    "associated_with": "主体与客体存在关联",
    "inhibits": "主体抑制客体",
    "activates": "主体激活客体",
    "part_of": "主体是客体的一部分",
    "is_a": "主体是客体的一种（类型）",
    "measured_by": "主体由客体测量",
    "compared_to": "主体相对客体的比较",
    "has_property": "主体具有某属性/数值",
    "located_in": "主体位于客体",
    "precedes": "主体先于客体",
}
DIRECT_EVIDENCE = "direct"
INFERRED_EVIDENCE = "inferred"
CONDITION_RE = re.compile(
    r"\b(only|under|given|provided|assuming|when|if|requires?|restricted to|limited to|"
    r"at least|at most|up to|subject to|in patients with|in the presence of)\b|"
    r"仅|只有|仅在|前提|假设|条件下|当|需要|受限|不超过|至少|在.*中", re.I)
COMPOUND_RE = re.compile(
    r"\b(and|also|as well as|both|moreover|furthermore|in addition|not only)\b|"
    r"并且|而且|同时|以及|既.*又|不仅.*还", re.I)
CAUSAL_IN_ASSERT_RE = re.compile(
    r"\b(because|therefore|thus|hence|leads? to|results? in|caus(?:e|es|ed)|due to)\b|"
    r"因为|因此|所以|导致|从而|由于", re.I)


def norm_ws(s):
    return re.sub(r"\s+", " ", s).strip()


def sha256_text(s):
    import hashlib
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- source meta

def extract_source_meta(parsed, case=None):
    """Best-effort source metadata from PDF metadata + front matter; missing
    fields are not_reported (never guessed)."""
    md = (parsed or {}).get("source", {}).get("metadata", {}) or {}
    title = None
    if parsed and parsed.get("title"):
        title = norm_ws(parsed["title"].get("text", ""))
    title = title or md.get("title") or None
    authors = md.get("author") or None
    year = None
    for k in ("creationDate", "modDate"):
        v = md.get(k) or ""
        m = re.search(r"(19|20)\d{2}", str(v))
        if m:
            year = m.group(0)
            break
    doi = None
    front = " ".join(b.get("text", "") for b in (parsed or {}).get("blocks", [])[:12])
    m = re.search(r"10\.\d{4,9}/[^\s\"<>]+", front)
    if m:
        doi = m.group(0).rstrip(".,;)")
    return {
        "title": title or "not_reported",
        "authors": authors or "not_reported",
        "year": year or "not_reported",
        "version": md.get("format") or "not_reported",
        "doi": doi or "not_reported",
        "source_sha256": (parsed or {}).get("source", {}).get("sha256"),
        "page_count": (parsed or {}).get("source", {}).get("page_count"),
        "extraction_method": "pdf_metadata+front_matter",
    }


def candidate_paragraphs(parsed, limit=60):
    """Result/conclusion-like paragraphs as assertion candidates (machine hint)."""
    out = []
    for b in (parsed or {}).get("blocks", []):
        if b["kind"] != "paragraph":
            continue
        t = norm_ws(b["text"])
        if len(t) < 40:
            continue
        path = " ".join(b.get("section_path", [])).lower()
        score = 0
        if re.search(r"result|finding|conclusion|discussion|结果|结论|发现", path):
            score += 2
        if re.search(r"\d|increase|decrease|significant|表明|显示|提高|降低", t, re.I):
            score += 1
        out.append({"block_id": b["id"], "page": b["page"], "bbox": b["bbox"],
                    "section_path": b.get("section_path", []), "text": t,
                    "candidate_score": score})
    out.sort(key=lambda x: -x["candidate_score"])
    return out[:limit]


def nanopub_template(source_meta):
    return {
        "schema": SCHEMA,
        "nanopub": {
            "id": "np-001",
            "assertion": {
                "subject": None, "relation": None, "object": None,
                "conditions": [], "qualifiers": [],
                "statement": None, "falsifiable": True,
            },
            "evidence": {
                "quote": None, "block_id": None, "page": None, "bbox": None,
                "char_span": None, "type": DIRECT_EVIDENCE,
                "minimal_sufficient": True,
            },
            "provenance": dict(source_meta),
            "confidence": {"level": None, "basis": None},
        },
        "relation_vocabulary": RELATION_VOCAB,
        "rules": [
            "Split each conclusion into single, independently falsifiable assertions.",
            "Keep conditions/qualifiers (only/under/at least...) on the assertion.",
            "Bind the MINIMAL sufficient evidence quote + real block_id/page/bbox.",
            "Mark evidence type direct vs inferred; inferred needs a basis.",
            "relation MUST be from the controlled vocabulary.",
            "Fill provenance (paper/authors/year/version/DOI); missing -> not_reported.",
            "Give a confidence level + basis; never fabricate identifiers.",
        ],
    }


# ---------------------------------------------------------------- verification

def verify_nanopubs(nanopubs, parsed=None, source_meta=None):
    """nanopubs: list of nanopub dicts (see template). Checks granularity,
    evidence binding/fidelity, relation vocab, provenance chain, identifiers."""
    report = {"schema": SCHEMA, "tool_version": TOOL_VERSION,
              "issues": [], "per_nanopub": [], "summary": {}}
    issues = report["issues"]
    block_text = {}
    block_page = {}
    if parsed:
        for b in parsed.get("blocks", []):
            block_text[b["id"]] = norm_ws(b.get("text", ""))
            block_page[b["id"]] = b.get("page")
    seen_ids = set()
    n = len(nanopubs)
    ok_count = 0
    for np in nanopubs:
        nid = np.get("id")
        local = []
        a = np.get("assertion", {})
        ev = np.get("evidence", {})
        prov = np.get("provenance", {})
        conf = np.get("confidence", {})

        def add(t, **kw):
            local.append(dict(type=t, **kw))

        # identifier
        if not nid:
            add("identifier_missing")
        elif nid in seen_ids:
            add("identifier_duplicate", id=nid)
        seen_ids.add(nid)

        # granularity: subject/relation/object present
        subj, rel, obj = a.get("subject"), a.get("relation"), a.get("object")
        if not subj or not obj:
            add("assertion_incomplete", missing=[k for k, v in
                (("subject", subj), ("object", obj)) if not v])
        stmt = a.get("statement") or ""
        # over-broad: universal quantifiers without conditions
        if re.search(r"\b(all|every|always|any|none|never)\b|所有|全部|总是|任何|从不", stmt, re.I) \
           and not a.get("conditions"):
            add("assertion_over_broad", hint="universal claim lacks conditions/qualifiers")
        # compound: multiple conjunctions suggests >1 assertion
        if len(COMPOUND_RE.findall(stmt)) >= 2:
            add("assertion_compound", hint="split into single assertions")
        # causal relation but evidence merely correlational
        if rel in ("causes", "increases", "decreases", "inhibits", "activates") \
           and ev.get("type") == INFERRED_EVIDENCE and not conf.get("basis"):
            add("causal_claim_unsupported", relation=rel)

        # relation vocabulary
        if rel is None:
            add("relation_missing")
        elif rel not in RELATION_VOCAB:
            add("relation_not_in_vocabulary", relation=rel)

        # evidence binding
        quote = ev.get("quote")
        bid = ev.get("block_id")
        if not quote:
            add("evidence_missing")
        else:
            if bid and block_text:
                if bid not in block_text:
                    add("evidence_block_unknown", block_id=bid)
                else:
                    if norm_ws(quote) not in block_text[bid]:
                        add("evidence_quote_not_in_source", block_id=bid)
                    if ev.get("page") is not None and block_page.get(bid) is not None \
                       and ev["page"] != block_page[bid]:
                        add("evidence_page_mismatch", block_id=bid)
            elif not bid and ev.get("char_span") is None:
                add("evidence_location_missing")
        if ev.get("type") not in (DIRECT_EVIDENCE, INFERRED_EVIDENCE):
            add("evidence_type_invalid", type=ev.get("type"))
        if ev.get("type") == INFERRED_EVIDENCE and not conf.get("basis"):
            add("inferred_evidence_no_basis")

        # provenance chain
        for k in ("title", "authors", "year", "doi"):
            v = prov.get(k)
            if v is None:
                add("provenance_field_missing", field=k)
        # confidence
        if not conf.get("level") or not conf.get("basis"):
            add("confidence_incomplete")

        report["per_nanopub"].append({"id": nid, "issues": local,
                                      "status": "ok" if not local else "needs_review"})
        issues.extend(dict(i, nanopub_id=nid) for i in local)
        if not local:
            ok_count += 1
    report["summary"] = {"total": n, "ok": ok_count, "needs_review": n - ok_count,
                         "issue_count": len(issues), "pass": n > 0 and not issues}
    return report


# ---------------------------------------------------------------- export

def _rdf_escape(s):
    return str(s).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def _rdf_str(s):
    """Escaped Turtle/TriG quoted string literal."""
    return '"%s"' % _rdf_escape(s)


def to_trig(nanopubs, base="http://example.org/np/"):
    """Valid TriG: one named graph per nanopub holding its assertion triples,
    plus head/provenance triples in the default graph. Graphs are never nested
    (nested graph blocks are not legal TriG), so standard RDF parsers accept it.
    Assertion, evidence and provenance IRIs stay linked via np:hasAssertion /
    np:hasProvenance, so a consumer can walk the chain without manual cleanup."""
    lines = ["@prefix np: <http://www.nanopub.org/nschema#> .",
             "@prefix ex: <http://example.org/vocab#> .",
             "@prefix dc: <http://purl.org/dc/terms/> .",
             "@prefix prov: <http://www.w3.org/ns/prov#> .", ""]
    heads, provs = [], []
    for np in nanopubs:
        nid = np.get("id", "np-unknown")
        g = base + nid
        a, ev = np.get("assertion", {}), np.get("evidence", {})
        pv, conf = np.get("provenance", {}), np.get("confidence", {})
        lines.append("<%s> {" % g)
        lines.append('  <%s#assertion> ex:subject %s ;' % (g, _rdf_str(a.get("subject"))))
        lines.append('    ex:relation %s ;' % _rdf_str(a.get("relation")))
        lines.append('    ex:object %s ;' % _rdf_str(a.get("object")))
        for c in a.get("conditions") or []:
            lines.append('    ex:condition %s ;' % _rdf_str(c))
        for q in a.get("qualifiers") or []:
            lines.append('    ex:qualifier %s ;' % _rdf_str(q))
        lines.append('    ex:statement %s .' % _rdf_str(a.get("statement")))
        lines.append("}")
        lines.append("")
        heads.append('<%s> a np:Nanopublication ;\n'
                     '  np:hasAssertion <%s#assertion> ;\n'
                     '  np:hasProvenance <%s#provenance> .' % (g, g, g))
        pl = ['<%s#provenance> a prov:Entity ;' % g,
              '  dc:title %s ;' % _rdf_str(pv.get("title")),
              '  dc:creator %s ;' % _rdf_str(pv.get("authors")),
              '  dc:date %s ;' % _rdf_str(pv.get("year")),
              '  ex:version %s ;' % _rdf_str(pv.get("version")),
              '  ex:doi %s ;' % _rdf_str(pv.get("doi")),
              '  ex:sourceSha256 %s ;' % _rdf_str(pv.get("source_sha256")),
              '  ex:evidenceQuote %s ;' % _rdf_str(ev.get("quote")),
              '  ex:evidenceBlock %s ;' % _rdf_str(ev.get("block_id")),
              '  ex:evidenceType %s ;' % _rdf_str(ev.get("type")),
              '  ex:page %s ;' % _rdf_str(ev.get("page")),
              '  ex:confidenceLevel %s ;' % _rdf_str(conf.get("level")),
              '  ex:confidenceBasis %s .' % _rdf_str(conf.get("basis"))]
        provs.append("\n".join(pl))
    if heads:
        lines.append("# nanopub head + provenance (default graph)")
        lines.extend(heads)
        lines.append("")
        lines.extend(provs)
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- selftest

def selftest():
    results = []
    def check(name, cond, detail=""):
        results.append({"name": name, "pass": bool(cond), "detail": detail})
    parsed = {"source": {"sha256": "abc", "page_count": 4,
                         "metadata": {"title": "A Study of X", "author": "Doe J",
                                      "creationDate": "D:20200101"}},
              "title": {"text": "A Study of X"},
              "blocks": [
                  {"id": "b1", "kind": "paragraph", "page": 3, "bbox": [0, 0, 1, 1],
                   "section_path": ["Results"],
                   "text": "The drug reduces tumor size by 30 % in patients with stage II cancer (p < 0.05)."},
                  {"id": "b2", "kind": "paragraph", "page": 1, "bbox": [0, 0, 1, 1],
                   "section_path": [], "text": "DOI 10.1234/example.2020.001"},
              ]}
    meta = extract_source_meta(parsed)
    check("meta_title", meta["title"] == "A Study of X", str(meta))
    check("meta_year", meta["year"] == "2020", str(meta))
    check("meta_doi", meta["doi"] == "10.1234/example.2020.001", str(meta))
    cands = candidate_paragraphs(parsed)
    check("candidates_ranked", cands and cands[0]["block_id"] == "b1", str(cands[:1]))
    tmpl = nanopub_template(meta)
    check("template_vocab", "causes" in tmpl["relation_vocabulary"])
    good = [{
        "id": "np-001",
        "assertion": {"subject": "drug", "relation": "decreases", "object": "tumor size",
                      "conditions": ["patients with stage II cancer"], "qualifiers": ["by 30 %"],
                      "statement": "The drug reduces tumor size by 30 % in patients with stage II cancer.",
                      "falsifiable": True},
        "evidence": {"quote": "The drug reduces tumor size by 30 % in patients with stage II cancer",
                     "block_id": "b1", "page": 3, "bbox": [0, 0, 1, 1],
                     "type": "direct", "minimal_sufficient": True},
        "provenance": meta,
        "confidence": {"level": "high", "basis": "direct quote with p-value"},
    }]
    rep = verify_nanopubs(good, parsed, meta)
    check("verify_good_pass", rep["summary"]["pass"], json.dumps(rep["issues"], ensure_ascii=False))
    # bad: unknown relation, fake quote, missing provenance, over-broad, compound
    bad = json.loads(json.dumps(good))
    bad[0]["assertion"]["relation"] = "magic_relation"
    bad[0]["assertion"]["statement"] = "The drug always cures all cancers and also prevents recurrence."
    bad[0]["assertion"]["conditions"] = []
    bad[0]["evidence"]["quote"] = "fabricated quote not in source"
    bad[0]["provenance"]["doi"] = None
    bad[0]["id"] = "np-001"
    bad.append(json.loads(json.dumps(bad[0])))  # duplicate id
    rep2 = verify_nanopubs(bad, parsed, meta)
    types = {i["type"] for i in rep2["issues"]}
    check("detect_bad_relation", "relation_not_in_vocabulary" in types, str(types))
    check("detect_fake_quote", "evidence_quote_not_in_source" in types, str(types))
    check("detect_over_broad", "assertion_over_broad" in types, str(types))
    check("detect_compound", "assertion_compound" in types, str(types))
    check("detect_provenance_gap", "provenance_field_missing" in types, str(types))
    check("detect_dup_id", "identifier_duplicate" in types, str(types))
    trig = to_trig(good)
    check("trig_has_graph", "<http://example.org/np/np-001>" in trig and "np:hasAssertion" in trig)
    check("trig_has_relation", 'ex:relation "decreases"' in trig)
    n_pass = sum(1 for r in results if r["pass"])
    print(json.dumps({"selftest": "%d/%d PASS" % (n_pass, len(results)), "results": results},
                     ensure_ascii=False, indent=1))
    return 0 if n_pass == len(results) else 1


# ---------------------------------------------------------------- CLI

def cmd_prepare(args):
    sys.path.insert(0, HERE)
    import caseio
    case, case_id, fields, notes = caseio.load_case(args.case, args.input_dir)
    os.makedirs(args.work, exist_ok=True)
    log = caseio.Logger()
    for x in notes:
        log(x)
    pdfs = caseio.find_pdfs(case, args.input_dir)
    parsed = None
    if pdfs:
        summary, parsed, md, pdir = caseio.parse_pdf(pdfs[0], args.work, render_pages=0)
        log("PDF parsed: %s status=%s" % (pdfs[0], summary.get("status")))
        meta = extract_source_meta(parsed, case)
        cands = candidate_paragraphs(parsed)
    else:
        txts = caseio.find_files(case, args.input_dir, (".md", ".txt", ".tex"))
        if txts:
            text = caseio.read_text(txts[0])
            meta = {"title": os.path.basename(txts[0]), "authors": "not_reported",
                    "year": "not_reported", "version": "not_reported",
                    "doi": "not_reported", "source_sha256": sha256_text(text),
                    "extraction_method": "plain_text"}
            cands = [{"block_id": None, "page": None, "bbox": None,
                      "char_span": [m.start(), m.end()], "text": norm_ws(m.group(0)),
                      "candidate_score": 0}
                     for m in re.finditer(r"[^\n]+", text) if len(m.group(0)) > 40][:60]
            log("text material: %s" % txts[0])
        else:
            log("no material found")
            meta, cands = {"extraction_method": "none"}, []
    tmpl = nanopub_template(meta)
    out = {"schema": SCHEMA, "tool_version": TOOL_VERSION, "case_id": case_id,
           "source_meta": meta, "candidates": cands, "template": tmpl,
           "counts": {"candidates": len(cands)}}
    with open(os.path.join(args.work, "nanopub_prepare.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    log("prepare done: %d candidates" % len(cands))
    with open(os.path.join(args.work, "prepare.log"), "w", encoding="utf-8") as f:
        f.write("\n".join(log.lines) + "\n")
    print(json.dumps({"status": "ok" if cands else "failed", "candidates": len(cands),
                      "work": args.work}, ensure_ascii=False))
    return 0 if cands else 1


def cmd_verify(args):
    with open(args.nanopubs, "r", encoding="utf-8") as f:
        nps = json.load(f)
    if isinstance(nps, dict):
        nps = nps.get("nanopubs", [])
    parsed = None
    if args.parsed and os.path.exists(args.parsed):
        with open(args.parsed, "r", encoding="utf-8") as f:
            parsed = json.load(f)
    rep = verify_nanopubs(nps, parsed)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)
    print(json.dumps(rep["summary"], ensure_ascii=False))
    return 0


def cmd_export(args):
    with open(args.nanopubs, "r", encoding="utf-8") as f:
        nps = json.load(f)
    if isinstance(nps, dict):
        nps = nps.get("nanopubs", [])
    trig = to_trig(nps)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(trig)
    print(json.dumps({"exported": len(nps), "out": args.out}, ensure_ascii=False))
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--case", default="/input/case.json")
    p.add_argument("--input-dir", default="/input")
    p.add_argument("--work", default="/app/work")
    p.set_defaults(fn=cmd_prepare)
    v = sub.add_parser("verify")
    v.add_argument("--nanopubs", required=True)
    v.add_argument("--parsed", default=None)
    v.add_argument("--out", required=True)
    v.set_defaults(fn=cmd_verify)
    e = sub.add_parser("export")
    e.add_argument("--nanopubs", required=True)
    e.add_argument("--out", required=True)
    e.set_defaults(fn=cmd_export)
    t = sub.add_parser("selftest")
    t.set_defaults(fn=lambda a: selftest())
    args = ap.parse_args()
    sys.exit(args.fn(args))


if __name__ == "__main__":
    main()
