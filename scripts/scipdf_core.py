#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scipdf_parse.py — layout-aware scientific PDF parser with evidence anchors.

Part of the `scipdf-evidence` skill (Reading 01 / Research PDF Parsing).
Deterministic core: PyMuPDF + Python stdlib only. Optional: pdfplumber,
tesseract (binary) for scanned pages. No network access, no model calls.

Subcommands:
  parse     PDF -> parsed.json / document.md / anchors.jsonl / self_check.json / summary.json
  doctor    report runtime dependencies (engines, versions, OCR availability)
  selftest  build a synthetic two-column paper, parse it, assert structural facts

Design goals (the four questions of the challenge):
  提得全 extract every text line verbatim; account for 100% of lines (body vs artifacts)
  排得对 column-aware reading order (full-width bands + left->right columns)
  拆得清 sections / tables / equations / captions / references as structured blocks
  核得回 every block and line carries page + bbox + method + confidence;
         unreadable content is flagged, never guessed.
"""

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict

SCHEMA = "scipdf-parse/v1"
TOOL_VERSION = "1.0.0"

# ---------------------------------------------------------------- utilities

def _fitz():
    try:
        import pymupdf as fitz  # PyMuPDF >= 1.24 canonical name
        return fitz
    except ImportError:
        try:
            import fitz  # legacy alias
            return fitz
        except ImportError:
            return None


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def norm_ws(s):
    return re.sub(r"\s+", " ", s).strip()


def is_cjk(ch):
    return "\u4e00" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u303f"


def cjk_ratio(s):
    if not s:
        return 0.0
    return sum(1 for c in s if is_cjk(c)) / len(s)


PUA_RE = re.compile(r"[\ue000-\uf8ff\ufffd\x00-\x08\x0b\x0c\x0e-\x1f]")

CAPTION_RE = re.compile(
    r"^\s*(fig(?:ure)?\.?|figs\.?|table|tab\.?|图|表|scheme|algorithm|算法)\s*"
    r"([0-9]+[A-Za-z]?|[IVXLC]+)\s*[:：.．|]\s*",
    re.IGNORECASE,
)
EQ_NUM_RE = re.compile(r"^\(?([A-Za-z]?[0-9]+(?:\.[0-9]+)?)\)?$")
HEADING_NUM_RE = re.compile(r"^(\d+(?:\.\d+)*|[IVXLC]+)[\.\s]+(\S.*)$")
HEADING_WORDS = {
    "abstract", "introduction", "background", "related work", "method", "methods",
    "methodology", "materials and methods", "experimental", "experiments",
    "experiment", "results", "discussion", "conclusion", "conclusions",
    "summary", "acknowledgments", "acknowledgements", "references",
    "bibliography", "appendix", "supplementary", "摘要", "引言", "绪论",
    "方法", "实验", "结果", "讨论", "结论", "参考文献", "附录", "致谢",
}
REF_LABEL_RE = re.compile(r"^\s*(\[\d+\]|\d+\.)\s+")
PAGE_NUM_RE = re.compile(r"^\s*([0-9]{1,4}|[ivxlc]{1,7})\s*$")

SUPER_MAP = {c: u for c, u in zip("0123456789+-=()ni", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱ")}
SUB_MAP = {c: u for c, u in zip("0123456789+-=()aeoxhklmnpsjt", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₒₓₕₖₗₘₙₚₛⱼₜ")}


def bbox_union(boxes):
    boxes = [b for b in boxes if b]
    if not boxes:
        return None
    return [min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes)]


def bbox_area(b):
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def bbox_contains(outer, inner, tol=1.0):
    return (outer[0] - tol <= inner[0] and outer[1] - tol <= inner[1]
            and outer[2] + tol >= inner[2] and outer[3] + tol >= inner[3])


def overlap_ratio(a, b):
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    return inter / min(bbox_area(a), bbox_area(b)) if min(bbox_area(a), bbox_area(b)) > 0 else 0.0


# ---------------------------------------------------------------- extraction

def extract_page_lines(page, pno):
    """Return (lines, image_blocks, draw_stats). Each line keeps verbatim spans."""
    lines, images = [], []
    d = page.get_text("dict")
    for bno, block in enumerate(d.get("blocks", [])):
        if block.get("type") == 1:
            images.append({"bbox": list(block["bbox"]),
                           "width": block.get("width"), "height": block.get("height")})
            continue
        for lno, line in enumerate(block.get("lines", [])):
            spans = []
            for s in line.get("spans", []):
                txt = s.get("text", "")
                if txt == "":
                    continue
                spans.append({
                    "text": txt,
                    "bbox": [round(v, 2) for v in s["bbox"]],
                    "size": round(s.get("size", 0.0), 2),
                    "font": s.get("font", ""),
                    "flags": int(s.get("flags", 0)),
                    "origin": [round(v, 2) for v in s.get("origin", (0, 0))],
                })
            if not spans:
                continue
            text = "".join(s["text"] for s in spans)
            if not text.strip():
                continue
            bb = bbox_union([s["bbox"] for s in spans])
            sizes = [s["size"] for s in spans]
            maxsize = max(sizes)
            base_sp = max(spans, key=lambda s: s["size"])
            baseline = base_sp["origin"][1]
            # script detection: PyMuPDF flag bit0 = superscript; geometry for subscript
            for s in spans:
                script = None
                if s["flags"] & 1:
                    script = "super"
                elif s["size"] < 0.92 * maxsize:
                    dy = s["origin"][1] - baseline
                    if dy < -0.18 * maxsize:
                        script = "super"
                    elif dy > 0.12 * maxsize:
                        script = "sub"
                s["script"] = script
            lines.append({
                "id": "p%04d-l%04d" % (pno, len(lines)),
                "page": pno,
                "bbox": [round(v, 2) for v in bb],
                "text": text,
                "spans": spans,
                "size": round(maxsize, 2),
                "dir": list(line.get("dir", (1, 0))),
                "block_no": bno,
            })
    try:
        drawings = page.get_drawings()
        draw_stats = {"paths": len(drawings)}
    except Exception:
        draw_stats = {"paths": 0}
    return lines, images, draw_stats


def body_font_size(all_lines):
    sizes = Counter()
    for l in all_lines:
        sizes[round(l["size"], 1)] += max(1, len(l["text"].strip()))
    if not sizes:
        return 10.0
    return sizes.most_common(1)[0][0]


def classify_bands(lines, W, H, pno, body_size, page_count):
    """Split lines into top/bottom artifact bands and body. Page-1 title exempt."""
    top, bottom, body = [], [], []
    for l in lines:
        y0, y1 = l["bbox"][1], l["bbox"][3]
        vertical = abs(l["dir"][0]) < 0.5  # rotated / sideways text
        if vertical:
            top.append(l)  # treated as margin artifact later
            l["_band"] = "margin"
            continue
        if y1 < 0.085 * H:
            l["_band"] = "top"
            top.append(l)
        elif y0 > 0.925 * H:
            l["_band"] = "bottom"
            bottom.append(l)
        else:
            l["_band"] = "body"
            body.append(l)
    # page-1 largest-font top lines are title/authors, not running headers
    if pno == 1 and top:
        biggest = max(l["size"] for l in top)
        if biggest >= body_size * 1.15:
            keep = [l for l in top if l["size"] >= body_size * 1.15]
            for l in keep:
                l["_band"] = "body"
                top.remove(l)
                body.append(l)
            body.sort(key=lambda l: (l["bbox"][1], l["bbox"][0]))
    return top, bottom, body


def detect_running_artifacts(pages_lines, page_count):
    """Identify repeated header/footer strings across pages (digits normalized)."""
    def key(t):
        return re.sub(r"[0-9]+", "#", norm_ws(t)).lower()
    top_keys, bottom_keys = Counter(), Counter()
    for pno, (top, bottom, _body) in pages_lines.items():
        for l in top:
            top_keys[key(l["text"])] += 1
        for l in bottom:
            bottom_keys[key(l["text"])] += 1
    thresh = max(2, int(page_count * 0.4))
    run_top = {k for k, c in top_keys.items() if c >= thresh and k}
    run_bottom = {k for k, c in bottom_keys.items() if c >= thresh and k}
    return run_top, run_bottom


def detect_columns(body_lines, W, body_size=10.0):
    """X-projection valley detection on body-size flow lines only.

    Full-width lines (title/abstract/captions/headings) must not fill the
    gutter in the histogram, so they are excluded from the projection but
    still participate in band ordering later.
    """
    default = {"count": 1, "separators": [], "confidence": 0.9, "method": "x_projection"}
    # blocks containing any very wide line are full-width regions (title,
    # abstract, captions): exclude the WHOLE block, because its wrapped
    # short lines would otherwise fill the gutter in the projection.
    wide_blocks = {l.get("block_no", -1) for l in body_lines
                   if (l["bbox"][2] - l["bbox"][0]) > 0.60 * W}
    wide_blocks.discard(-1)

    def proj_ok(l):
        return (l["size"] <= body_size * 1.08
                and (l["bbox"][2] - l["bbox"][0]) < 0.60 * W
                and l.get("block_no", -1) not in wide_blocks
                and not CAPTION_RE.match(l["text"].strip())
                and not (l["spans"] and l["spans"][-1]["text"].strip().startswith("(")
                         and EQ_NUM_RE.match(l["spans"][-1]["text"].strip())))
    flow = [l for l in body_lines if proj_ok(l)]
    if len(flow) < 10:
        flow = [l for l in body_lines
                if (l["bbox"][2] - l["bbox"][0]) < 0.60 * W
                and l.get("block_no", -1) not in wide_blocks]
    if len(flow) < 10:
        return default
    bins = 120
    hist = [0.0] * bins
    for l in flow:
        x0, x1 = l["bbox"][0], l["bbox"][2]
        w = max(1, len(l["text"].strip()))
        b0 = max(0, int(x0 / W * bins))
        b1 = min(bins - 1, int(x1 / W * bins))
        for b in range(b0, b1 + 1):
            hist[b] += w
    mx = max(hist) or 1.0
    lo, hi = int(bins * 0.22), int(bins * 0.78)
    valleys, cur = [], None
    for b in range(lo, hi):
        if hist[b] < 0.045 * mx:
            cur = [b, b] if cur is None else [cur[0], b]
        else:
            if cur and cur[1] - cur[0] + 1 >= 2:
                valleys.append(cur)
            cur = None
    if cur and cur[1] - cur[0] + 1 >= 2:
        valleys.append(cur)
    seps = []
    for v in valleys[:2]:
        sx0, sx1 = v[0] / bins * W, (v[1] + 1) / bins * W
        ll = [l for l in flow if l["bbox"][2] < sx0]
        rl = [l for l in flow if l["bbox"][0] > sx1]
        left = sum(len(l["text"]) for l in ll)
        right = sum(len(l["text"]) for l in rl)
        total = left + right
        # a gutter needs real content on both sides; a text-poor right column
        # (mostly tables/equations) still qualifies via the line-count rule
        balanced = total > 0 and left / total > 0.10 and right / total > 0.10
        enough_lines = len(ll) >= 3 and len(rl) >= 2
        if balanced or enough_lines:
            seps.append([round(sx0, 2), round(sx1, 2)])
    if not seps:
        return default
    depth = 1.0 - (max(hist[int((s[0] + s[1]) / 2 / W * bins)] for s in seps) / mx)
    return {"count": len(seps) + 1, "separators": seps,
            "confidence": round(min(0.99, 0.6 + 0.4 * depth), 3), "method": "x_projection"}


def merge_same_baseline(ordered):
    """Merge far-apart line fragments sharing a text baseline.

    PyMuPDF splits e.g. 'E = mc2' and its right-edge number '(1)' into two
    lines when the horizontal gap is large. Merging on (page, column,
    rounded baseline) restores one visual equation line. Only lines whose
    vertical overlap is near-total and whose gap exceeds 1.5x font size are
    merged, so normal two-column flow is never affected.
    """
    MATH_RE = re.compile(r"[=∑∫∂√±]")

    def is_num_line(l):
        t = l["text"].strip()
        return bool(EQ_NUM_RE.match(t)) and len(t) <= 8

    def is_math_line(l):
        return bool(MATH_RE.search(l["text"])) or any(s.get("script") for s in l["spans"])

    groups = {}
    for l in ordered:
        if not (is_num_line(l) or is_math_line(l)):
            continue
        base = max(l["spans"], key=lambda s: s["size"])["origin"][1] if l["spans"] else l["bbox"][3]
        key = (l["page"], l.get("_col", 0), round(base, 0))
        groups.setdefault(key, []).append(l)
    absorbed = set()
    for key, ls in groups.items():
        if len(ls) < 2:
            continue
        ls.sort(key=lambda l: l["bbox"][0])
        anchor = ls[0]
        for other in ls[1:]:
            if other["id"] in absorbed or anchor["id"] in absorbed:
                continue
            if not ((is_math_line(anchor) and is_num_line(other))
                    or (is_num_line(anchor) and is_math_line(other))):
                continue
            gap = other["bbox"][0] - anchor["bbox"][2]
            oy = min(anchor["bbox"][3], other["bbox"][3]) - max(anchor["bbox"][1], other["bbox"][1])
            hmin = min(anchor["bbox"][3] - anchor["bbox"][1], other["bbox"][3] - other["bbox"][1])
            if gap > 1.5 * max(anchor["size"], other["size"], 1) and hmin > 0 and oy / hmin > 0.55:
                anchor["spans"] = anchor["spans"] + other["spans"]
                anchor["text"] = anchor["text"] + " " + other["text"]
                anchor["bbox"] = [round(v, 2) for v in bbox_union([anchor["bbox"], other["bbox"]])]
                anchor.setdefault("_merged_ids", []).append(other["id"])
                absorbed.add(other["id"])
    if absorbed:
        ordered = [l for l in ordered if l["id"] not in absorbed]
    return ordered


def order_lines(body_lines, colinfo, W):
    """Full-width bands partition the page; inside each band read columns L->R."""
    seps = colinfo["separators"]
    if not seps:
        ordered = sorted(body_lines, key=lambda l: (round(l["bbox"][1], 1), l["bbox"][0]))
        for l in ordered:
            l["_col"] = 0
        return ordered, []
    fw, cols = [], defaultdict(list)
    conflicts = []
    for l in body_lines:
        x0, x1 = l["bbox"][0], l["bbox"][2]
        crosses = any(x0 < s[0] - 2 and x1 > s[1] + 2 for s in seps)
        is_eq = bool(re.search(r"[=∑∫∂√±]", l["text"])) or \
            any(s.get("script") for s in l["spans"])
        is_cap = bool(CAPTION_RE.match(l["text"].strip()))
        if (crosses or (x1 - x0) > 0.82 * W) and not is_eq and not is_cap:
            l["_col"] = -1
            fw.append(l)
        else:
            if is_eq and l["spans"]:
                # equation number may reach into the gutter/right column;
                # assign by the core (all spans except a trailing number)
                core = l["spans"][:-1] if EQ_NUM_RE.match(l["spans"][-1]["text"].strip()) \
                    else l["spans"]
                cb = bbox_union([s["bbox"] for s in core]) or l["bbox"]
                cx = (cb[0] + cb[2]) / 2
            else:
                cx = (x0 + x1) / 2
            ci = 0
            for s in seps:
                if cx > s[1]:
                    ci += 1
            l["_col"] = ci
            cols[ci].append(l)
    fw.sort(key=lambda l: (l["bbox"][1], l["bbox"][0]))
    ordered = []
    ncol = colinfo["count"]
    for band in range(len(fw) + 1):
        if band < len(fw):
            ordered.append(fw[band])
        for ci in range(ncol):
            band_lines = []
            for l in cols[ci]:
                yc = (l["bbox"][1] + l["bbox"][3]) / 2
                b = sum(1 for f in fw if (f["bbox"][1] + f["bbox"][3]) / 2 < yc)
                if b == band:
                    band_lines.append(l)
            band_lines.sort(key=lambda l: (round(l["bbox"][1], 1), l["bbox"][0]))
            ordered.extend(band_lines)
    seen = {id(l) for l in ordered}
    for l in body_lines:
        if id(l) not in seen:
            ordered.append(l)
            conflicts.append(l["id"])
    return ordered, conflicts


# ---------------------------------------------------------------- classification

def line_kind(l, body_size, in_refs):
    t = l["text"].strip()
    bb = l["bbox"]
    if CAPTION_RE.match(t):
        return "caption"
    # equation: right-edge number token, line has math-ish content
    spans = l["spans"]
    if len(spans) >= 2:
        last = spans[-1]["text"].strip()
        if EQ_NUM_RE.match(last) and spans[-1]["bbox"][0] > bb[0] + 0.45 * (bb[2] - bb[0]):
            core = "".join(s["text"] for s in spans[:-1]).strip()
            if core and re.search(r"[=<>+\-∑∫∂√±×·^_α-ωΑ-Ω]", core):
                return "equation"
    # equation core whose number lives on a separate baseline-aligned line
    if re.search(r"[=∑∫∂√±]", t) and l.get("_eq_number_from"):
        return "equation"
    if any(s.get("script") for s in spans) and re.search(r"[=∑∫∂√±]", t):
        return "equation_candidate"
    head = HEADING_NUM_RE.match(t)
    kw = norm_ws(t).lower().rstrip(":：.")
    bold = any(s["flags"] & 16 for s in spans)
    if (head and (l["size"] >= body_size * 1.02 or bold) and len(t) < 120) or \
       (kw in HEADING_WORDS and len(t) < 80 and (l["size"] >= body_size * 1.02 or bold)):
        return "heading"
    if kw in HEADING_WORDS and len(t) < 80:
        return "heading"
    if in_refs and REF_LABEL_RE.match(t):
        return "ref_entry"
    return "body"


def build_paragraphs(ordered, kind_map, body_size):
    """Group consecutive body lines into paragraphs; other kinds are own blocks."""
    blocks, cur = [], []

    def flush():
        if not cur:
            return
        texts, flags = [], []
        for i, l in enumerate(cur):
            t = l["text"]
            if i > 0:
                prev = cur[i - 1]["text"]
                if prev.endswith("-") and t[:1].islower() and cjk_ratio(prev) < 0.2:
                    texts[-1] = texts[-1][:-1]
                    texts.append(t)
                    flags.append("dehyphenated")
                    continue
                sep = "" if (cjk_ratio(prev) > 0.3 or cjk_ratio(t) > 0.3) else " "
                texts.append(sep + t)
            else:
                texts.append(t)
        bb = bbox_union([l["bbox"] for l in cur])
        blocks.append({
            "kind": "paragraph", "page": cur[0]["page"], "bbox": bb,
            "column": cur[0].get("_col", 0),
            "text": "".join(texts),
            "line_ids": [l["id"] for l in cur],
            "flags": sorted(set(flags)),
            "confidence": 0.95,
        })
        cur.clear()

    heights = [l["bbox"][3] - l["bbox"][1] for l in ordered if kind_map[l["id"]] == "body"]
    med_h = statistics.median(heights) if heights else body_size * 1.2
    prev = None
    for l in ordered:
        k = kind_map[l["id"]]
        if k != "body":
            flush()
            blocks.append({"kind": k, "page": l["page"], "bbox": l["bbox"],
                           "column": l.get("_col", 0), "text": l["text"],
                           "line_ids": [l["id"]], "flags": [], "confidence": 0.9})
            prev = None
            continue
        if prev is not None:
            gap = l["bbox"][1] - prev["bbox"][3]
            same_col = l.get("_col") == prev.get("_col")
            dx = abs(l["bbox"][0] - prev["bbox"][0])
            if not same_col or gap > 1.45 * med_h or gap < -0.6 * med_h or dx > 30:
                flush()
        cur.append(l)
        prev = l
    flush()
    return blocks


def build_sections(blocks):
    tree, stack, current = [], [], []
    last_title = None
    for b in blocks:
        if b["kind"] != "heading":
            b["section_path"] = list(current)
            continue
        t = norm_ws(b["text"])
        if t.lower() == last_title:
            # duplicate heading (e.g. repeated running section label): keep
            # the block but do not create a second tree node
            b["section_path"] = list(current[:-1]) if current else []
            b["flags"].append("duplicate_heading")
            continue
        last_title = t.lower()
        m = HEADING_NUM_RE.match(t)
        if m and re.match(r"^\d", m.group(1)):
            level = m.group(1).count(".") + 1
            number, title = m.group(1), m.group(2)
        elif m:
            level, number, title = 1, m.group(1), m.group(2)
        else:
            level, number, title = 1, None, t
        if title.lower().rstrip(":：.") in {"references", "bibliography", "参考文献"}:
            b["flags"].append("references_start")
        while stack and stack[-1][0] >= level:
            stack.pop()
            current.pop()
        node = {"id": "sec-%03d" % len(tree), "level": level, "number": number,
                "title": title, "page": b["page"], "bbox": b["bbox"],
                "block_id": b["id"]}
        tree.append(node)
        stack.append((level, node))
        current.append(title)
        b["section_path"] = list(current[:-1])
        b["section_id"] = node["id"]
    return tree


def split_references(blocks):
    refs, cur = [], None
    in_refs = False
    for b in blocks:
        if b["kind"] == "heading" and "references_start" in b.get("flags", []):
            in_refs = True
            continue
        if not in_refs:
            continue
        if b["kind"] == "heading" and "references_start" not in b.get("flags", []):
            in_refs = False
            continue
        if b["kind"] == "ref_entry":
            if cur:
                refs.append(cur)
            m = REF_LABEL_RE.match(b["text"].strip())
            cur = {"id": "ref-%03d" % len(refs), "label": m.group(1) if m else None,
                   "page": b["page"], "bbox": b["bbox"], "text": b["text"].strip(),
                   "block_ids": [b["id"]]}
        elif cur is not None and b["kind"] == "paragraph":
            cur["text"] += " " + b["text"]
            cur["block_ids"].append(b["id"])
            cur["bbox"] = bbox_union([cur["bbox"], b["bbox"]])
    if cur:
        refs.append(cur)
    return refs


def extract_tables(page, pno, fitz):
    out = []
    try:
        tabs = page.find_tables()
    except Exception:
        return out
    for tno, t in enumerate(getattr(tabs, "tables", []) or []):
        try:
            rows = t.extract()
        except Exception:
            rows = []
        rows = [["" if c is None else norm_ws(str(c)) for c in row] for row in rows]
        ncol = max((len(r) for r in rows), default=0)
        rows = [r + [""] * (ncol - len(r)) for r in rows]
        # drop columns that are empty in every row (find_tables over-segmentation)
        if ncol:
            keep = [ci for ci in range(ncol) if any(r[ci] for r in rows)]
            if keep and len(keep) < ncol:
                rows = [[r[ci] for ci in keep] for r in rows]
                ncol = len(keep)
        header = None
        try:
            if t.header and t.header.names:
                header = [norm_ws(str(x)) if x else "" for x in t.header.names]
        except Exception:
            pass
        empty = sum(1 for r in rows for c in r if c == "")
        total = max(1, ncol * len(rows))
        out.append({
            "id": "p%04d-t%02d" % (pno, tno), "page": pno,
            "bbox": [round(v, 2) for v in t.bbox],
            "rows": rows, "header": header,
            "n_rows": len(rows), "n_cols": ncol,
            "empty_cell_ratio": round(empty / total, 3),
            "method": "pymupdf.find_tables", "confidence": 0.85,
            "flags": [],
        })
    return out


def table_continuations(tables):
    for i in range(1, len(tables)):
        a, b = tables[i - 1], tables[i]
        if b["page"] == a["page"] + 1 and a["n_cols"] == b["n_cols"] and a["n_cols"] > 1:
            xa, xb = a["bbox"], b["bbox"]
            if abs(xa[0] - xb[0]) < 12 and abs(xa[2] - xb[2]) < 12:
                b["flags"].append("possible_continuation_of:" + a["id"])
                b["confidence"] = 0.7


def equation_tex_like(line):
    parts = []
    spans = line["spans"]
    # trailing equation number is kept in `number` / \tag, not in the formula
    if spans and EQ_NUM_RE.match(spans[-1]["text"].strip()) and \
       spans[-1]["bbox"][0] > line["bbox"][0] + 0.45 * (line["bbox"][2] - line["bbox"][0]):
        spans = spans[:-1]
    for s in spans:
        t = s["text"]
        if s.get("script") == "super":
            parts.append("^{%s}" % t)
        elif s.get("script") == "sub":
            parts.append("_{%s}" % t)
        else:
            parts.append(t)
    return "".join(parts).strip()


def equation_unicode_hint(line):
    parts, ok = [], True
    for s in line["spans"]:
        t = s["text"]
        if s.get("script") == "super":
            mapped = "".join(SUPER_MAP.get(c, c) for c in t)
            if any(c not in SUPER_MAP for c in t):
                ok = False
            parts.append(mapped)
        elif s.get("script") == "sub":
            mapped = "".join(SUB_MAP.get(c, c) for c in t)
            if any(c not in SUB_MAP for c in t):
                ok = False
            parts.append(mapped)
        else:
            parts.append(t)
    return "".join(parts), ok


def collect_equations(blocks, lines_by_id):
    eqs = []
    for b in blocks:
        if b["kind"] not in ("equation", "equation_candidate"):
            continue
        lid = b["line_ids"][0]
        line = lines_by_id[lid]
        num = None
        if b["kind"] == "equation":
            last = line["spans"][-1]["text"].strip()
            m = EQ_NUM_RE.match(last)
            num = m.group(1) if m else None
            core_text = "".join(s["text"] for s in line["spans"][:-1]).strip()
        else:
            core_text = b["text"]
        uni, uni_ok = equation_unicode_hint(line)
        eqs.append({
            "id": "eq-%03d" % len(eqs), "number": num, "page": b["page"],
            "bbox": b["bbox"], "text": core_text,
            "tex_like": equation_tex_like(line),
            "unicode_hint": uni if uni_ok else None,
            "block_id": b["id"],
            "confidence": 0.85 if num else 0.6,
            "flags": [] if num else ["unnumbered_candidate"],
        })
    return eqs


def collect_figures(images_by_page, blocks, page_sizes):
    figs = []
    captions = [b for b in blocks if b["kind"] == "caption"
                and re.match(r"^\s*(fig|图)", b["text"], re.IGNORECASE)]
    used = set()
    for pno, imgs in images_by_page.items():
        for img in imgs:
            if bbox_area(img["bbox"]) < 400:
                continue
            cap, best = None, 1e9
            for c in captions:
                if c["page"] != pno or c["id"] in used:
                    continue
                d = min(abs(c["bbox"][1] - img["bbox"][3]), abs(img["bbox"][1] - c["bbox"][3]))
                horiz = overlap_ratio([img["bbox"][0], 0, img["bbox"][2], 1],
                                      [c["bbox"][0], 0, c["bbox"][2], 1])
                if d < 70 and horiz > 0.2 and d < best:
                    cap, best = c, d
            if cap:
                used.add(cap["id"])
            figs.append({"id": "fig-%03d" % len(figs), "page": pno,
                         "bbox": [round(v, 2) for v in img["bbox"]],
                         "kind": "raster", "caption_block_id": cap["id"] if cap else None,
                         "method": "image_block", "confidence": 0.9 if cap else 0.6,
                         "flags": [] if cap else ["no_caption_matched"]})
    # caption-only figures (vector graphics): region between caption and nearby text
    for c in captions:
        if c["id"] in used:
            continue
        figs.append({"id": "fig-%03d" % len(figs), "page": c["page"],
                     "bbox": c["bbox"], "kind": "vector_or_unknown",
                     "caption_block_id": c["id"], "method": "caption_anchor",
                     "confidence": 0.5, "flags": ["region_not_localized"]})
    return figs


def associate_table_captions(tables, blocks):
    caps = [b for b in blocks if b["kind"] == "caption"
            and re.match(r"^\s*(table|tab|表)", b["text"], re.IGNORECASE)]
    for t in tables:
        best, bd = None, 1e9
        for c in caps:
            if c["page"] != t["page"]:
                continue
            d = min(abs(c["bbox"][3] - t["bbox"][1]), abs(t["bbox"][3] - c["bbox"][1]))
            if d < 60 and d < bd:
                best, bd = c, d
        t["caption_block_id"] = best["id"] if best else None
        if best is None:
            t["flags"].append("no_caption_matched")


def footnotes_and_artifacts(pages_lines, run_top, run_bottom, body_size):
    artifacts = {"headers": [], "footers": [], "page_numbers": [],
                 "margin_stamps": [], "footnotes": []}
    def key(t):
        return re.sub(r"[0-9]+", "#", norm_ws(t)).lower()
    for pno, (top, bottom, body) in pages_lines.items():
        for l in top + bottom:
            t = l["text"].strip()
            band = l.get("_band")
            entry = {"page": pno, "bbox": l["bbox"], "text": l["text"], "line_id": l["id"]}
            if band == "margin":
                artifacts["margin_stamps"].append(entry)
            elif PAGE_NUM_RE.match(t) and band in ("top", "bottom"):
                artifacts["page_numbers"].append(entry)
            elif band == "top" and key(t) in run_top:
                artifacts["headers"].append(entry)
            elif band == "bottom" and key(t) in run_bottom:
                artifacts["footers"].append(entry)
            elif band == "bottom":
                artifacts["footers"].append(dict(entry, flags=["non_repeated_bottom"]))
            else:
                artifacts["headers"].append(dict(entry, flags=["non_repeated_top"]))
        # footnotes: small-font lines near bottom of body area
        H = None
        for l in body:
            if l["size"] < body_size * 0.88 and l["bbox"][1] > 0:
                pass
        # handled per-page with page height in parse_doc
    return artifacts


def page_footnotes(body_lines, H, body_size, pno):
    out = []
    for l in body_lines:
        t = l["text"].strip()
        if l["bbox"][1] > 0.80 * H and l["size"] < body_size * 0.9 and \
           re.match(r"^([0-9\*†‡§¶]|\[\d+\])\s*\S", t):
            out.append({"page": pno, "bbox": l["bbox"], "text": l["text"],
                        "line_id": l["id"], "confidence": 0.6,
                        "flags": ["heuristic_footnote"]})
    return out


# ---------------------------------------------------------------- OCR fallback

def ocr_engines():
    found = []
    if shutil.which("tesseract"):
        found.append("tesseract")
    for mod in ("pytesseract", "easyocr", "paddleocr"):
        try:
            __import__(mod)
            found.append(mod)
        except Exception:
            pass
    return found


def ocr_page_tesseract(page, pno, dpi=200):
    """Render page and OCR via tesseract TSV (word boxes). Returns lines or None."""
    fitz = _fitz()
    zoom = dpi / 72.0
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
    import tempfile
    with tempfile.TemporaryDirectory(prefix="scipdf-ocr-") as td:
        img = os.path.join(td, "page.png")
        out = os.path.join(td, "res")
        pix.save(img)
        try:
            subprocess.run(["tesseract", img, out, "-l", "eng", "tsv"],
                           check=True, capture_output=True, timeout=180)
        except Exception:
            try:
                subprocess.run(["tesseract", img, out, "tsv"],
                               check=True, capture_output=True, timeout=180)
            except Exception:
                return None
        tsv = out + ".tsv"
        if not os.path.exists(tsv):
            return None
        groups = defaultdict(list)
        with open(tsv, "r", encoding="utf-8", errors="replace") as f:
            for row in csv.DictReader(f, delimiter="\t"):
                try:
                    if int(row.get("level", 0)) != 5:
                        continue
                    txt = row.get("text", "") or ""
                    if not txt.strip():
                        continue
                    conf = float(row.get("conf", -1))
                    k = (row["block_num"], row["par_num"], row["line_num"])
                    groups[k].append((int(row["left"]), int(row["top"]),
                                      int(row["width"]), int(row["height"]), txt, conf))
                except Exception:
                    continue
        lines = []
        for k in sorted(groups):
            ws = sorted(groups[k], key=lambda w: w[0])
            text = " ".join(w[4] for w in ws)
            x0 = min(w[0] for w in ws) / zoom
            y0 = min(w[1] for w in ws) / zoom
            x1 = max(w[0] + w[2] for w in ws) / zoom
            y1 = max(w[1] + w[3] for w in ws) / zoom
            confs = [w[5] for w in ws if w[5] >= 0]
            conf = statistics.mean(confs) / 100.0 if confs else None
            lines.append({"id": "p%04d-ocr%04d" % (pno, len(lines)), "page": pno,
                          "bbox": [round(v, 2) for v in (x0, y0, x1, y1)],
                          "text": text, "spans": [], "size": 0.0,
                          "dir": [1, 0], "block_no": -1,
                          "_ocr_conf": round(conf, 3) if conf is not None else None})
        return lines


# ---------------------------------------------------------------- self check

def self_check(doc_lines, blocks, tables, equations, pages_meta, uncertainties,
               artifact_ids=None):
    assigned = Counter()
    for b in blocks:
        for lid in b["line_ids"]:
            assigned[lid] += 1
    for l in doc_lines:
        for mid in l.get("_merged_ids", []):
            assigned[mid] += 1  # absorbed into anchor line (equation number)
    all_ids = {l["id"] for l in doc_lines}
    artifact_ids = set(artifact_ids or ())
    checks = {}
    missing = sorted(all_ids - set(assigned) - artifact_ids)
    dup = sorted([k for k, c in assigned.items() if c > 1])
    checks["line_inventory"] = {
        "total_lines": len(all_ids),
        "assigned_to_blocks": len(set(assigned) & all_ids),
        "assigned_to_artifacts": len(artifact_ids & all_ids),
        "unassigned_line_ids": missing[:50],
        "duplicate_assignments": dup[:50],
        "pass": not missing and not dup,
    }
    # reading order sanity: within same page+column, y must be non-decreasing
    violations = []
    last = {}
    for b in blocks:
        k = (b["page"], b.get("column", 0))
        y = b["bbox"][1]
        if k in last and y < last[k] - 2.0:
            violations.append(b["id"])
        last[k] = max(last.get(k, y), y)
    checks["reading_order_monotonic"] = {"violations": violations[:50],
                                         "pass": not violations}
    # table rectangularity
    bad = [t["id"] for t in tables if len({len(r) for r in t["rows"]}) > 1]
    checks["tables_rectangular"] = {"bad_tables": bad, "pass": not bad}
    # symbol fidelity audit
    pua = []
    for l in doc_lines:
        if PUA_RE.search(l["text"]):
            pua.append({"line_id": l["id"], "page": l["page"],
                        "chars": sorted(set(PUA_RE.findall(l["text"])))})
    checks["symbol_audit"] = {"suspect_lines": pua[:50], "pass": not pua}
    greek = Counter()
    for l in doc_lines:
        for ch in l["text"]:
            if "\u0370" <= ch <= "\u03ff" or "\u2100" <= ch <= "\u214f":
                greek[ch] += 1
    checks["greek_inventory"] = dict(greek)
    eq_numbered = sum(1 for e in equations if e["number"])
    checks["equations"] = {"total": len(equations), "numbered": eq_numbered}
    ok = all(c.get("pass", True) for c in checks.values() if isinstance(c, dict))
    return {"pass": ok, "checks": checks}


# ---------------------------------------------------------------- markdown

def to_markdown(parsed):
    out = ["<!-- scipdf-parse %s | source sha256:%s -->" % (SCHEMA, parsed["source"]["sha256"][:16])]
    title = parsed.get("title")
    if title:
        out.append("# " + title["text"])
        out.append("<!-- block:%s page:%d -->" % (title["id"], title["page"]))
    cur_page = None
    sec_by_block = {s["block_id"]: s for s in parsed["sections"]}
    table_by_block = {}
    for t in parsed["tables"]:
        if t.get("_block_id"):
            table_by_block[t["_block_id"]] = t
    eq_by_block = {e["block_id"]: e for e in parsed["equations"]}
    ref_blocks = set()
    for r in parsed["references"]:
        ref_blocks.update(r["block_ids"])
    for b in parsed["blocks"]:
        if b["page"] != cur_page:
            cur_page = b["page"]
            out.append("\n<!-- ===== page %d ===== -->\n" % cur_page)
        if b["id"] in ref_blocks:
            continue
        anchor = "<!-- block:%s page:%d bbox:[%s] -->" % (
            b["id"], b["page"], ",".join("%.1f" % v for v in b["bbox"]))
        k = b["kind"]
        if k == "heading":
            s = sec_by_block.get(b["id"])
            lvl = min(6, (s["level"] + 1) if s else 2)
            out.append("\n" + "#" * lvl + " " + b["text"].strip())
            out.append(anchor)
        elif k == "caption":
            out.append("\n*" + b["text"].strip() + "*")
            out.append(anchor)
        elif k in ("equation", "equation_candidate"):
            e = eq_by_block.get(b["id"])
            tex = e["tex_like"] if e else b["text"]
            num = (" \\tag{%s}" % e["number"]) if e and e["number"] else ""
            out.append("\n$$ " + tex + num + " $$")
            out.append(anchor)
        elif k == "table_placeholder":
            t = table_by_block.get(b["id"])
            if t:
                out.append("\n" + table_md(t))
                out.append(anchor)
        elif k == "figure_placeholder":
            out.append("\n[figure region %s]" % b["bbox"])
            out.append(anchor)
        else:
            out.append("\n" + b["text"])
            out.append(anchor)
    if parsed["references"]:
        out.append("\n## References (extracted entries)\n")
        for r in parsed["references"]:
            out.append("- %s <!-- %s page:%d -->" % (r["text"], r["id"], r["page"]))
    arts = parsed["artifacts"]
    if any(arts.values()):
        out.append("\n## Page artifacts (kept out of body)\n")
        for kind, items in arts.items():
            for it in items:
                out.append("- [%s p%d] %s" % (kind, it["page"], norm_ws(it["text"])))
    if parsed["uncertainties"]:
        out.append("\n## Uncertainties / unreadable regions\n")
        for u in parsed["uncertainties"]:
            out.append("- p%s %s: %s" % (u.get("page", "?"), u["issue"], u["detail"]))
    return "\n".join(out) + "\n"


def table_md(t):
    rows = t["rows"]
    if not rows:
        return "[empty table %s]" % t["id"]
    header = t["header"] or rows[0]
    body = rows if t["header"] else rows[1:]
    def esc(c):
        return c.replace("|", "\\|")
    lines = ["| " + " | ".join(esc(c) for c in header) + " |",
             "|" + "|".join(["---"] * len(header)) + "|"]
    for r in body:
        r = (r + [""] * len(header))[:len(header)]
        lines.append("| " + " | ".join(esc(c) for c in r) + " |")
    return "\n".join(lines)


# ---------------------------------------------------------------- main parse

def parse_doc(pdf_path, outdir, ocr_mode="auto", render_pages=0, max_pages=0):
    t0 = time.time()
    fitz = _fitz()
    if fitz is None:
        return {"status": "failed", "reasons": ["PyMuPDF not installed; run: python -m pip install pymupdf"]}
    os.makedirs(outdir, exist_ok=True)
    uncertainties, reasons = [], []
    try:
        doc = fitz.open(pdf_path)
    except Exception as e:
        return {"status": "failed", "reasons": ["cannot open PDF: %s" % e]}
    if doc.needs_pass:
        ok = doc.authenticate("")
        if not ok:
            return {"status": "failed",
                    "reasons": ["encrypted PDF; password required; no content extracted"],
                    "source": {"path": os.path.abspath(pdf_path)}}
    page_count = doc.page_count
    if max_pages > 0:
        page_count = min(page_count, max_pages)
    engines = ocr_engines()
    pages_meta, pages_lines, images_by_page = [], {}, {}
    all_lines, draw_total = [], 0
    for pno in range(1, page_count + 1):
        page = doc[pno - 1]
        W, H = page.rect.width, page.rect.height
        lines, images, draw_stats = extract_page_lines(page, pno)
        draw_total += draw_stats["paths"]
        images_by_page[pno] = images
        all_lines.extend(lines)
        pages_lines[pno] = (lines, W, H, page)
        pages_meta.append({"page": pno, "width": round(W, 2), "height": round(H, 2),
                           "rotation": page.rotation, "text_chars": sum(len(l["text"]) for l in lines),
                           "image_blocks": len(images), "drawing_paths": draw_stats["paths"],
                           "status": "ok", "flags": []})
    body_size = body_font_size(all_lines)
    run_top, run_bottom = detect_running_artifacts(
        {p: classify_bands(v[0], v[1], v[2], p, body_size, page_count)
         for p, v in pages_lines.items()}, page_count)
    artifacts = {"headers": [], "footers": [], "page_numbers": [],
                 "margin_stamps": [], "footnotes": []}
    def akey(t):
        return re.sub(r"[0-9]+", "#", norm_ws(t)).lower()
    blocks, tables, equations = [], [], []
    lines_by_id = {l["id"]: l for l in all_lines}
    colinfos = {}
    title_block = None
    for pno in range(1, page_count + 1):
        lines, W, H, page = pages_lines[pno]
        top, bottom, body = classify_bands(lines, W, H, pno, body_size, page_count)
        pm = pages_meta[pno - 1]
        # artifacts
        for l in top + bottom:
            t = l["text"].strip()
            band = l.get("_band")
            entry = {"page": pno, "bbox": l["bbox"], "text": l["text"], "line_id": l["id"]}
            if band == "margin":
                artifacts["margin_stamps"].append(entry)
            elif PAGE_NUM_RE.match(t):
                artifacts["page_numbers"].append(entry)
            elif band == "top" and akey(t) in run_top:
                artifacts["headers"].append(entry)
            elif band == "bottom" and akey(t) in run_bottom:
                artifacts["footers"].append(entry)
            elif band == "bottom":
                artifacts["footers"].append(dict(entry, flags=["non_repeated_bottom"]))
            else:
                artifacts["headers"].append(dict(entry, flags=["non_repeated_top"]))
        artifact_ids = {e["line_id"] for k in artifacts.values() for e in k if e["page"] == pno}
        body = [l for l in body if l["id"] not in artifact_ids]
        fn = page_footnotes(body, H, body_size, pno)
        if fn:
            artifacts["footnotes"].extend(fn)
            fn_ids = {f["line_id"] for f in fn}
            body = [l for l in body if l["id"] not in fn_ids]
        # no text layer / garbled -> OCR
        text_chars = sum(len(l["text"].strip()) for l in body)
        garbled = sum(1 for l in body if PUA_RE.search(l["text"]))
        need_ocr = (text_chars < 40 and len(images) > 0) or \
                   (garbled > max(2, 0.05 * len(body)) and len(body) > 0)
        if text_chars < 40 and len(images) == 0 and draw_total == 0:
            pm["status"] = "empty_page"
            pm["flags"].append("no_content")
        if need_ocr or ocr_mode == "force":
            if "tesseract" in engines:
                ocr_lines = ocr_page_tesseract(page, pno)
                if ocr_lines:
                    low = [l["id"] for l in ocr_lines
                           if l.get("_ocr_conf") is not None and l["_ocr_conf"] < 0.6]
                    pm["flags"].append("ocr_applied")
                    pm["ocr_line_count"] = len(ocr_lines)
                    if low:
                        pm["flags"].append("ocr_low_confidence")
                        uncertainties.append({"page": pno, "issue": "ocr_low_confidence",
                                              "detail": "%d OCR lines below 0.6 confidence" % len(low),
                                              "suggestion": "manual review of rendered page"})
                    for l in ocr_lines:
                        l["_band"] = "body"
                        l["_col"] = 0
                    body = ocr_lines
                    all_lines.extend(ocr_lines)
                    lines_by_id.update({l["id"]: l for l in ocr_lines})
                    pm["method"] = "ocr:tesseract"
                else:
                    pm["status"] = "unreadable"
                    pm["flags"].append("ocr_failed")
                    uncertainties.append({"page": pno, "issue": "ocr_failed",
                                          "detail": "tesseract returned no usable text",
                                          "suggestion": "manual transcription"})
            else:
                pm["status"] = "unreadable" if text_chars < 40 else "degraded"
                pm["flags"].append("no_text_layer" if text_chars < 40 else "garbled_font_suspected")
                uncertainties.append({"page": pno,
                                      "issue": pm["flags"][-1],
                                      "detail": "no OCR engine available (install tesseract)",
                                      "suggestion": "install tesseract or transcribe manually"})
                if render_pages:
                    try:
                        pix = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
                        pix.save(os.path.join(outdir, "page-%04d.png" % pno))
                        pm["preview"] = "page-%04d.png" % pno
                    except Exception:
                        pass
        if not body:
            colinfos[pno] = {"count": 1, "separators": [], "confidence": 1.0, "method": "empty"}
            pm["columns"] = colinfos[pno]
            continue
        # tables first: their cells must not pollute column projection or flow
        ptables = extract_tables(page, pno, fitz)
        table_line_ids = set()
        for t in ptables:
            tb = t["bbox"]
            inside = []
            for l in body:
                cx = (l["bbox"][0] + l["bbox"][2]) / 2
                cy = (l["bbox"][1] + l["bbox"][3]) / 2
                if tb[0] - 2 <= cx <= tb[2] + 2 and tb[1] - 2 <= cy <= tb[3] + 2:
                    inside.append(l)
            t["line_ids"] = [l["id"] for l in inside]
            table_line_ids.update(t["line_ids"])
        body_flow = [l for l in body if l["id"] not in table_line_ids]
        colinfo = detect_columns(body_flow, W, body_size)
        colinfos[pno] = colinfo
        pm["columns"] = colinfo
        ordered, conflicts = order_lines(body_flow, colinfo, W)
        ordered = merge_same_baseline(ordered)
        if pno == 1:
            # title zone = from top down to the first heading / abstract /
            # caption; everything inside stays first, in visual order
            zone_end = None
            for l in ordered:
                t = norm_ws(l["text"])
                kw = t.lower().rstrip(":：.")
                if HEADING_NUM_RE.match(t) or kw in {"abstract", "摘要", "references",
                                                     "bibliography", "参考文献"}:
                    zone_end = l["bbox"][1]
                    break
            if zone_end is not None:
                zone = [l for l in ordered if l["bbox"][1] < zone_end]
                rest = [l for l in ordered if l["bbox"][1] >= zone_end]
                zone.sort(key=lambda l: (round(l["bbox"][1], 1), l["bbox"][0]))
                ordered = zone + rest
            # full-width lines in the title/abstract zone (above the first
            # column heading) must read top-to-bottom, not as band separators
            first_col_head = None
            for l in ordered:
                if l.get("_col", -1) >= 0 and HEADING_NUM_RE.match(norm_ws(l["text"])):
                    first_col_head = l["bbox"][1]
                    break
            if first_col_head is not None:
                head = [l for l in ordered if l["bbox"][1] < first_col_head]
                tail = [l for l in ordered if l["bbox"][1] >= first_col_head]
                head.sort(key=lambda l: (round(l["bbox"][1], 1), l["bbox"][0]))
                ordered = head + tail
        if conflicts:
            uncertainties.append({"page": pno, "issue": "order_conflict",
                                  "detail": "lines not placed by band rule: %s" % conflicts[:10],
                                  "suggestion": "verify reading order visually"})
        flow = ordered
        in_refs = False
        kind_map = {}
        for l in flow:
            k = line_kind(l, body_size, in_refs)
            if k == "heading":
                kw = norm_ws(l["text"]).lower().rstrip(":：.")
                in_refs = kw in {"references", "bibliography", "参考文献"} or \
                    bool(re.match(r"^(references|bibliography|参考文献)", kw))
            kind_map[l["id"]] = k
        pblocks = build_paragraphs(flow, kind_map, body_size)
        # insert table/figure placeholders at correct flow position
        for t in ptables:
            t["_block_id"] = "p%04d-T%02d" % (pno, len(blocks))
            ph = {"kind": "table_placeholder", "page": pno, "bbox": t["bbox"],
                  "column": 0, "text": "[table %s]" % t["id"],
                  "line_ids": t["line_ids"], "flags": [], "confidence": t["confidence"],
                  "id": t["_block_id"]}
            pos = len(pblocks)
            for i, b in enumerate(pblocks):
                if b["bbox"][1] > t["bbox"][1]:
                    pos = i
                    break
            pblocks.insert(pos, ph)
            tables.append(t)
        for img in images_by_page[pno]:
            if bbox_area(img["bbox"]) < 400:
                continue
            ph = {"kind": "figure_placeholder", "page": pno,
                  "bbox": [round(v, 2) for v in img["bbox"]], "column": 0,
                  "text": "[figure region]", "line_ids": [], "flags": [],
                  "confidence": 0.8}
            pos = len(pblocks)
            for i, b in enumerate(pblocks):
                if b["bbox"][1] > img["bbox"][1]:
                    pos = i
                    break
            pblocks.insert(pos, ph)
        for b in pblocks:
            b["id"] = "p%04d-b%03d" % (pno, len(blocks))
            b["method"] = "text_layer" if pm.get("method") != "ocr:tesseract" else "ocr:tesseract"
            blocks.append(b)
        if pno == 1 and title_block is None:
            first_struct = None
            for b in pblocks:
                if b["kind"] == "heading":
                    first_struct = b["bbox"][1]
                    break
            cands = [b for b in pblocks if b["kind"] in ("paragraph", "heading")
                     and b["bbox"][1] < 0.35 * H
                     and (first_struct is None or b["bbox"][1] < first_struct)]
            if cands:
                biggest = max(cands, key=lambda b: max(
                    (lines_by_id[lid]["size"] for lid in b["line_ids"]), default=0))
                bsize = max((lines_by_id[lid]["size"] for lid in biggest["line_ids"]), default=0)
                if bsize >= body_size * 1.15:
                    title_block = {"id": biggest["id"], "page": pno,
                                   "text": biggest["text"], "bbox": biggest["bbox"]}
    # global structures
    for i, b in enumerate(blocks):
        b.setdefault("id", "b-%04d" % i)
    sections = build_sections(blocks)
    references = split_references(blocks)
    equations = collect_equations(blocks, lines_by_id)
    associate_table_captions(tables, blocks)
    table_continuations(tables)
    figures = collect_figures(images_by_page, blocks, pages_meta)
    # assign block ids to tables placeholders already set; map figures to placeholders
    artifact_ids = {e["line_id"] for k in artifacts.values() for e in k}
    checks = self_check(all_lines, blocks, tables, equations, pages_meta, uncertainties,
                        artifact_ids=artifact_ids)
    # coverage: every non-artifact line must be assigned
    assigned = {lid for b in blocks for lid in b["line_ids"]}
    assigned.update(mid for l in all_lines for mid in l.get("_merged_ids", []))
    unassigned = [l["id"] for l in all_lines if l["id"] not in assigned and l["id"] not in artifact_ids]
    if unassigned:
        checks["checks"]["line_inventory"]["unassigned_line_ids"] = unassigned[:50]
        checks["checks"]["line_inventory"]["pass"] = False
        checks["pass"] = False
        uncertainties.append({"page": None, "issue": "unassigned_lines",
                              "detail": "%d lines not placed in blocks" % len(unassigned),
                              "suggestion": "inspect anchors.jsonl"})
    status = "success"
    unreadable = [p["page"] for p in pages_meta if p["status"] == "unreadable"]
    if unreadable:
        status = "partial"
        reasons.append("unreadable pages: %s" % unreadable)
    if not checks["pass"]:
        status = "partial" if status == "success" else status
        reasons.append("self-check reported issues (see self_check.json)")
    if not blocks:
        status = "failed"
        reasons.append("no body content extracted")
    parsed = {
        "schema": SCHEMA, "tool_version": TOOL_VERSION, "case_id": None,
        "source": {"path": os.path.abspath(pdf_path), "sha256": sha256_file(pdf_path),
                   "bytes": os.path.getsize(pdf_path), "page_count": doc.page_count,
                   "parsed_pages": page_count, "metadata": doc.metadata,
                   "encrypted": bool(doc.is_encrypted)},
        "title": title_block,
        "pages": pages_meta,
        "columns": colinfos,
        "body_font_size": body_size,
        "blocks": blocks,
        "sections": sections,
        "tables": [{k: v for k, v in t.items() if k != "_block_id"} for t in tables],
        "equations": equations,
        "figures": figures,
        "references": references,
        "artifacts": artifacts,
        "reading_order": [b["id"] for b in blocks],
        "uncertainties": uncertainties,
        "status": status, "reasons": reasons,
        "timing_seconds": round(time.time() - t0, 3),
        "versions": {"python": sys.version.split()[0],
                     "pymupdf": getattr(fitz, "VersionBind", "?"),
                     "ocr_engines": engines},
    }
    # table block linkage for markdown
    for t in tables:
        t["_block_id"] = t.get("_block_id")
    parsed["tables"] = tables
    # write outputs
    with open(os.path.join(outdir, "parsed.json"), "w", encoding="utf-8") as f:
        json.dump(parsed, f, ensure_ascii=False, indent=1)
    with open(os.path.join(outdir, "document.md"), "w", encoding="utf-8") as f:
        f.write(to_markdown(parsed))
    with open(os.path.join(outdir, "anchors.jsonl"), "w", encoding="utf-8") as f:
        for l in all_lines:
            f.write(json.dumps({"id": l["id"], "page": l["page"], "bbox": l["bbox"],
                                "text": l["text"], "size": l["size"],
                                "ocr_conf": l.get("_ocr_conf")}, ensure_ascii=False) + "\n")
        for b in blocks:
            f.write(json.dumps({"id": b["id"], "kind": b["kind"], "page": b["page"],
                                "bbox": b["bbox"], "line_ids": b["line_ids"],
                                "method": b.get("method"), "confidence": b["confidence"],
                                "flags": b["flags"]}, ensure_ascii=False) + "\n")
    with open(os.path.join(outdir, "self_check.json"), "w", encoding="utf-8") as f:
        json.dump(checks, f, ensure_ascii=False, indent=1)
    summary = {
        "schema": SCHEMA, "status": status, "reasons": reasons,
        "source_sha256": parsed["source"]["sha256"],
        "page_count": doc.page_count, "parsed_pages": page_count,
        "counts": {"blocks": len(blocks), "sections": len(sections),
                   "tables": len(tables), "equations": len(equations),
                   "figures": len(figures), "references": len(references),
                   "lines": len(all_lines),
                   "artifacts": {k: len(v) for k, v in artifacts.items()}},
        "columns_per_page": {str(p): c["count"] for p, c in colinfos.items()},
        "self_check_pass": checks["pass"],
        "uncertainties": len(uncertainties),
        "unreadable_pages": unreadable,
        "timing_seconds": parsed["timing_seconds"],
        "outputs": ["parsed.json", "document.md", "anchors.jsonl",
                    "self_check.json", "summary.json"],
        "versions": parsed["versions"],
    }
    with open(os.path.join(outdir, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    doc.close()
    return summary


# ---------------------------------------------------------------- doctor

def doctor():
    fitz = _fitz()
    info = {"python": sys.version.split()[0], "executable": sys.executable,
            "pymupdf": None, "pdfplumber": False, "ocr_engines": ocr_engines(),
            "binaries": {b: bool(shutil.which(b)) for b in
                         ("tesseract", "pdftotext", "pdftoppm")}}
    if fitz is not None:
        info["pymupdf"] = getattr(fitz, "VersionBind", "?")
    try:
        import pdfplumber  # noqa
        info["pdfplumber"] = True
    except Exception:
        pass
    info["ready"] = fitz is not None
    print(json.dumps(info, ensure_ascii=False, indent=1))
    return 0 if info["ready"] else 1


# ---------------------------------------------------------------- selftest

def selftest():
    """Build a synthetic two-column paper with fitz, parse, assert structure."""
    fitz = _fitz()
    if fitz is None:
        print("FAIL: PyMuPDF not installed")
        return 1
    import tempfile
    td = tempfile.mkdtemp(prefix="scipdf-selftest-")
    pdf = os.path.join(td, "sample.pdf")
    doc = fitz.open()
    W, H = 612, 792
    for pno in (1, 2):
        page = doc.new_page(width=W, height=H)
        page.insert_text((72, 30), "Journal of Sample Studies 12 (2024) 100-110",
                         fontsize=8, fontname="helv")
        page.insert_text((300, 770), str(pno), fontsize=8, fontname="helv")
    page = doc[0]
    page.insert_text((72, 80), "A Layout-Aware Sample Paper for Parsing Tests",
                     fontsize=16, fontname="hebo")
    page.insert_text((72, 100), "Alice Author and Bob Builder", fontsize=10, fontname="helv")
    page.insert_text((72, 130), "Abstract", fontsize=11, fontname="hebo")
    page.insert_textbox(fitz.Rect(72, 138, 540, 190),
                        "This sample abstract describes a synthetic paper used to verify "
                        "column detection, table extraction and equation numbering. "
                        "It is intentionally short but spans the full page width.",
                        fontsize=9.5, fontname="helv")
    page.insert_text((72, 220), "1. Introduction", fontsize=11, fontname="hebo")
    left_lines = [
        "Reading order matters for scientific papers.",
        "Two-column layouts break naive extraction tools.",
        "Our method restores the original flow of text.",
        "We evaluate on synthetic and real documents.",
        "The parser keeps an anchor for every line.",
        "Evidence can be traced back to each page.",
    ]
    y = 236
    for t in left_lines:
        page.insert_text((72, y), t, fontsize=9.5, fontname="helv")
        y += 13
    page.insert_text((72, y + 8), "2. Method", fontsize=11, fontname="hebo")
    y += 24
    for t in ["We project line boxes onto the x axis.",
              "Valleys in the histogram mark gutters.",
              "Full-width bands split the page vertically.",
              "Columns are read left to right per band."]:
        page.insert_text((72, y), t, fontsize=9.5, fontname="helv")
        y += 13
    # right column: equation with superscript + number
    page.insert_text((322, 236), "The energy relation is given by", fontsize=9.5, fontname="helv")
    page.insert_text((322, 256), "E = mc", fontsize=10, fontname="helv")
    page.insert_text((356, 252), "2", fontsize=7, fontname="helv")
    page.insert_text((510, 256), "(1)", fontsize=10, fontname="helv")
    page.insert_text((322, 280), "where c is the speed of light.", fontsize=9.5, fontname="helv")
    # table in right column
    page.insert_text((322, 320), "Table 1: Sample results.", fontsize=9, fontname="hebo")
    tx0, ty0, cw, rh = 322, 330, 72, 18
    rows = [["Method", "Acc", "F1"], ["Base", "0.81", "0.79"], ["Ours", "0.93", "0.91"]]
    for r in range(4):
        page.draw_line((tx0, ty0 + r * rh), (tx0 + 3 * cw, ty0 + r * rh))
    for c in range(4):
        page.draw_line((tx0 + c * cw, ty0), (tx0 + c * cw, ty0 + 3 * rh))
    for ri, row in enumerate(rows):
        for ci, cell in enumerate(row):
            page.insert_text((tx0 + ci * cw + 4, ty0 + ri * rh + 12), cell,
                             fontsize=9, fontname="helv")
    page.insert_text((322, 410), "Fig. 1. Overview of the pipeline.", fontsize=9, fontname="hebo")
    # small raster figure
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 40, 30))
    pix.set_rect(pix.irect, (200, 200, 220))
    page.insert_image(fitz.Rect(322, 420, 422, 495), pixmap=pix)
    page2 = doc[1]
    page2.insert_text((72, 80), "3. Results", fontsize=11, fontname="hebo")
    y = 96
    for t in ["Our parser recovers the correct order.",
              "Tables keep their cell ownership.",
              "Equation numbers stay attached.",
              "Headers and footers are separated."]:
        page2.insert_text((72, y), t, fontsize=9.5, fontname="helv")
        y += 13
    page2.insert_text((72, y + 10), "References", fontsize=11, fontname="hebo")
    y += 26
    page2.insert_text((72, y), "[1] A. Author. A study of columns. J. Sample, 2020.",
                      fontsize=9, fontname="helv")
    page2.insert_text((72, y + 14), "[2] B. Builder. Tables and text. Sample Press, 2021.",
                      fontsize=9, fontname="helv")
    doc.save(pdf)
    doc.close()
    outdir = os.path.join(td, "out")
    summary = parse_doc(pdf, outdir)
    with open(os.path.join(outdir, "parsed.json"), "r", encoding="utf-8") as f:
        parsed = json.load(f)
    results = []

    def check(name, cond, detail=""):
        results.append((name, bool(cond), detail))

    check("status_success", summary.get("status") == "success", str(summary.get("reasons")))
    p1cols = parsed["columns"].get("1", {}).get("count")
    check("two_columns_page1", p1cols == 2, "count=%s" % p1cols)
    heads = [s["title"] for s in parsed["sections"]]
    check("sections_found", any("Introduction" in h for h in heads)
          and any("Method" in h for h in heads), str(heads))
    check("table_found", len(parsed["tables"]) >= 1)
    if parsed["tables"]:
        t = parsed["tables"][0]
        check("table_shape", t["n_rows"] >= 3 and t["n_cols"] == 3,
              "%sx%s" % (t["n_rows"], t["n_cols"]))
        flat = [c for r in t["rows"] for c in r]
        check("table_cells", "0.93" in flat and "Method" in flat, str(flat))
    check("equation_numbered", any(e["number"] == "1" for e in parsed["equations"]),
          str([e["number"] for e in parsed["equations"]]))
    caps = [b["text"] for b in parsed["blocks"] if b["kind"] == "caption"]
    check("captions", len(caps) >= 2, str(caps))
    check("references", len(parsed["references"]) >= 2, str(len(parsed["references"])))
    body_text = " ".join(b["text"] for b in parsed["blocks"])
    check("no_header_in_body", "Journal of Sample Studies" not in body_text)
    check("no_pagenum_in_body", not any(b["text"].strip() in ("1", "2")
                                        for b in parsed["blocks"] if b["kind"] == "paragraph"))
    # reading order: left column intro before right column equation text
    ids = [b["id"] for b in parsed["blocks"]]
    def first_idx(pred):
        for i, b in enumerate(parsed["blocks"]):
            if pred(b):
                return i
        return 10 ** 9
    i_left = first_idx(lambda b: "Reading order matters" in b["text"])
    i_right = first_idx(lambda b: "energy relation" in b["text"])
    check("column_order_left_first", i_left < i_right, "%d vs %d" % (i_left, i_right))
    check("self_check_pass", parsed.get("status") == "success" and
          json.load(open(os.path.join(outdir, "self_check.json"), encoding="utf-8"))["pass"])
    check("figures", len(parsed["figures"]) >= 1)
    npass = sum(1 for _, ok, _ in results if ok)
    for name, ok, detail in results:
        print("%s %s%s" % ("PASS" if ok else "FAIL", name, (" | " + detail) if not ok else ""))
    print("selftest: %d/%d passed" % (npass, len(results)))
    print("sample pdf: %s" % pdf)
    print("sample out: %s" % outdir)
    return 0 if npass == len(results) else 2


# ---------------------------------------------------------------- CLI

def main():
    ap = argparse.ArgumentParser(description="scipdf-evidence: layout-aware PDF parser")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("parse", help="parse a PDF into structured evidence-anchored output")
    p.add_argument("pdf")
    p.add_argument("--out", default="scipdf_out")
    p.add_argument("--ocr", choices=["auto", "force", "off"], default="auto")
    p.add_argument("--render-pages", type=int, default=0,
                   help="render unreadable pages to PNG (1=on, 0=off)")
    p.add_argument("--max-pages", type=int, default=0)
    sub.add_parser("doctor", help="check runtime dependencies")
    sub.add_parser("selftest", help="synthetic end-to-end verification")
    args = ap.parse_args()
    if args.cmd == "doctor":
        sys.exit(doctor())
    if args.cmd == "selftest":
        sys.exit(selftest())
    if not os.path.exists(args.pdf):
        print(json.dumps({"status": "failed", "reasons": ["input PDF not found: %s" % args.pdf]}))
        sys.exit(1)
    summary = parse_doc(args.pdf, args.out, ocr_mode=args.ocr,
                        render_pages=args.render_pages, max_pages=args.max_pages)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    sys.exit(0 if summary.get("status") in ("success", "partial") else 1)


if __name__ == "__main__":
    main()
