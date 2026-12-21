#!/usr/bin/env python3
"""
Build a branded migration status report (single self-contained HTML file)
from a migration tracker CSV.

Usage:
    py build_report.py tracker.csv concierto.png [partner.png ...] client.png final.html

Arguments, in order:
    tracker.csv     Migration tracker CSV
    concierto.png   Concierto logo (shown top right)
    partner.png     Partner logo(s) (shown top left). Repeat for each partner.
    client.png      Client logo (shown top left, after partners)
    final.html      Output report

Options:
    --ec2           EC2 inventory CSV (adds section 2.8 EC2 Instance Status to the MGN dashboard)
    --client-name   Client name (default: taken from the client logo file name)
    --config        Optional JSON file for pending actions, owners, descope reasons, stages
    --title         Report title
    --subtitle      Report subtitle
    --as-of         Status date, e.g. "October 22, 2026"

Requires Python 3.8+ (standard library only).
"""
import argparse
from dataclasses import dataclass
import math
import base64
import csv
import html
import json
import mimetypes
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

# Tracker column names (first match wins). Headers are trimmed before matching.
ALIASES = {
    "host":     ["HostName", "Host Name", "Host", "Hostname"],
    "ip":       ["IP", "IP Address"],
    "status":   ["Migration Staus", "Migration Status", "Status"],
    "aws":      ["AWS Resource Name", "AWS Resource"],
    "comments": ["Comments", "Comment", "Notes"],
}

LABEL = {"done": "Completed", "pend": "In Progress", "desc": "Descoped"}
VALID_STAGE_VALUES = {"done", "open", "na", "unknown"}


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------
def categorize(raw: str) -> str:
    """Map a free-text tracker status to one of: done / pend / desc."""
    s = (raw or "").lower().replace(" ", "")
    if "desc" in s:
        return "desc"
    if "complete" in s or s == "done":
        return "done"
    return "pend"  # InProgress, Yet to Start Cutover, Not started, ...


def pick(row: dict, key: str) -> str:
    for name in ALIASES[key]:
        if name in row and row[name] is not None:
            return str(row[name]).strip()
    return ""


def split_fields(line: str) -> list:
    """Split one MGN row. Accepts the AWS export (whitespace-aligned) and CSV with or without quotes."""
    if "," in line:
        return [f.strip() for f in next(csv.reader([line]))]
    return line.split()


def _load_mgn_rows(lines: list, path: Path) -> list:
    """Read the AWS MGN export layout (whitespace-aligned, no commas):
    SERVER  SOURCE_IP  REPLICATION_START  SYNC%  REPLICATION  LIFECYCLE
    Status is derived from REPLICATION and SYNC%, since MGN has no status column."""
    rows = []
    for lineno, line in enumerate(lines[1:], 2):
        t = split_fields(line)
        if not t or "$" in line:
            continue
        if len(t) < 6:
            print(f"WARNING: skipped line {lineno} (incomplete row): {line.strip()}", file=sys.stderr)
            continue
        name, ip, start_raw, sync_tok, repl, life = t[0], t[1], t[2], t[3], t[4], t[5]
        try:
            sync = int(float(sync_tok.rstrip("%")))
        except ValueError:
            print(f"WARNING: skipped line {lineno} (bad SYNC%): {line.strip()}", file=sys.stderr)
            continue
        start = "N/A" if start_raw == "N/A" else start_raw[:16].replace("T", " ")
        cat = "done" if (repl == "CONTINUOUS" and sync >= 100) else "pend"
        rows.append({
            "host": name,
            "ip": ip,
            "status_raw": "Completed" if cat == "done" else "InProgress",
            "aws": "",
            "comments": f"Replication {repl}, sync {sync}%, lifecycle {life}, started {start} UTC",
            "cat": cat,
        })
    return rows


def load_rows(csv_path: Path) -> list:
    text = csv_path.read_text(encoding="utf-8-sig")
    lines = text.splitlines()
    if not lines:
        sys.exit(f"ERROR: {csv_path} is empty")

    header = lines[0]
    if is_mgn_header(split_fields(header)):
        rows = _load_mgn_rows(lines, csv_path)
        if not rows:
            sys.exit(f"ERROR: no host rows found in {csv_path}")
        return rows

    with csv_path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        rows = []
        for raw in reader:
            row = {(k or "").strip(): v for k, v in raw.items() if k}
            r = {
                "host": pick(row, "host"),
                "ip": pick(row, "ip"),
                "status_raw": pick(row, "status"),
                "aws": pick(row, "aws"),
                "comments": pick(row, "comments"),
            }
            if not r["host"]:
                continue
            r["cat"] = categorize(r["status_raw"])
            rows.append(r)
    if not rows:
        sys.exit(f"ERROR: no host rows found in {csv_path}")
    return rows


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def esc(s) -> str:
    return html.escape(str(s or ""), quote=True)


def logo_uri(path_str: Optional[str], base_dir: Path) -> Optional[str]:
    """Embed an image as a data URI so the HTML file is self-contained."""
    if not path_str:
        return None
    p = Path(path_str)
    if not p.is_absolute():
        p = base_dir / p
    if not p.exists():
        print(f"WARNING: logo not found, skipped: {p}", file=sys.stderr)
        return None
    raw = p.read_bytes()
    if not looks_like_image(raw):
        print(f"WARNING: {p} is not an image (it may have been overwritten by a report), skipped.",
              file=sys.stderr)
        return None
    mime = mimetypes.guess_type(p.name)[0] or "image/png"
    data = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{data}"


def name_from_file(path_str: Optional[str]) -> str:
    """'logos/nclouds.jpg' -> 'Nclouds'."""
    if not path_str:
        return ""
    return re.sub(r"[_\-]+", " ", Path(path_str).stem).strip().title()


def fill(template: str, values: dict) -> str:
    """Replace all @@NAME@@ placeholders in one pass."""
    return re.sub(r"@@[A-Z_]+@@", lambda m: values.get(m.group(0), m.group(0)), template)


def status_badge(cat: str) -> str:
    return f'<span class="st st-{cat}">{LABEL[cat]}</span>'


def names_for(rows: list, cat: str) -> str:
    return ", ".join(esc(r["host"]) for r in rows if r["cat"] == cat) or "None"


def build_stage_cells(row: dict, cfg_stages: dict) -> list:
    sym = {"done": ("&#10003;", "y"), "open": ("&#9679;", "o"),
           "na": ("&ndash;", "n"), "unknown": ("&ndash;", "n")}
    explicit = cfg_stages.get(row["host"], {})
    if explicit:
        vals = [explicit.get(k, "unknown") for k in ("replication", "target", "cutover")]
    elif row["cat"] == "done":
        vals = ["done", "done", "done"]
    elif row["cat"] == "desc":
        vals = ["na", "na", "na"]
    else:
        vals = ["unknown", "unknown", "unknown"]
    return [f'<span class="chk {sym[v][1]}">{sym[v][0]}</span>' for v in vals]


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------
def build_html(rows: list, cfg: dict, base_dir: Path) -> str:
    total = len(rows)
    done = sum(r["cat"] == "done" for r in rows)
    pend = sum(r["cat"] == "pend" for r in rows)
    desc = sum(r["cat"] == "desc" for r in rows)
    active = total - desc
    pct = round(done / active * 100) if active else 0
    done_deg = round(done / active * 360) if active else 0

    client = cfg.get("client", {}) if isinstance(cfg.get("client"), dict) else {}
    client_name = client.get("name", "")

    # Left side: partner logos, then client logo. Right side: Concierto.
    left_logos = []
    for p in cfg.get("partners", []):
        uri = logo_uri(p.get("logo"), base_dir)
        if uri:
            left_logos.append(f'<img src="{uri}" alt="{esc(p.get("name", "Partner"))}">')
    uri = logo_uri(client.get("logo"), base_dir)
    if uri:
        left_logos.append(f'<img src="{uri}" alt="{esc(client_name or "Client")}">')
    concierto_uri = logo_uri(cfg.get("concierto_logo"), base_dir)
    right_logo = f'<img src="{concierto_uri}" alt="Concierto">' if concierto_uri else ""

    reasons = cfg.get("descope_reasons", {})
    pending = cfg.get("pending")
    if pending is None:
        pending = [{"host": r["host"], "action": "Complete remaining migration steps",
                    "owner": "To be assigned", "next_step": r["comments"] or "-"}
                   for r in rows if r["cat"] == "pend"]

    kpis = f'''
      <button class="kpi" style="--kc:#4812A2" data-sheet="vm"><div class="lbl">Total Hosts</div><div class="v">{total}</div><div class="h">In migration inventory</div></button>
      <button class="kpi" style="--kc:#36A287" data-sheet="vm" data-filter="done"><div class="lbl">Completed</div><div class="v">{done}</div><div class="h">{names_for(rows, "done")}</div></button>
      <button class="kpi" style="--kc:#F36C24" data-sheet="vm" data-filter="pend"><div class="lbl">In Progress</div><div class="v">{pend}</div><div class="h">{names_for(rows, "pend")}</div></button>
      <button class="kpi" style="--kc:#8E8DA8" data-sheet="descoped"><div class="lbl">Descoped</div><div class="v">{desc}</div><div class="h">{names_for(rows, "desc")}</div></button>'''

    legend = f'''
              <div><i style="background:#36A287"></i>Completed <b>{done}</b></div>
              <div><i style="background:#FCB43F"></i>In Progress <b>{pend}</b></div>
              <div><i style="background:#8E8DA8"></i>Descoped (excluded) <b>{desc}</b></div>'''

    hl_items = []
    for r in rows:
        tick = {"done": ("ok", "&#10003;"), "pend": ("pend", "!"), "desc": ("desc", "&ndash;")}[r["cat"]]
        text = f'<b>{esc(r["host"])}</b>: {esc(r["comments"] or LABEL[r["cat"]])}'
        hl_items.append(f'<li><span class="tick {tick[0]}">{tick[1]}</span><span>{text}</span></li>')

    vm_rows = "\n".join(
        f'<tr data-st="{r["cat"]}"><td class="host">{esc(r["host"])}</td>'
        f'<td class="mono">{esc(r["ip"])}</td><td>{status_badge(r["cat"])}</td>'
        f'<td>{esc(r["aws"]) or "<span class=muted>&mdash;</span>"}</td>'
        f'<td>{esc(r["comments"])}</td></tr>'
        for r in rows)

    stage_rows = []
    for r in rows:
        rep, tgt, cut = build_stage_cells(r, cfg.get("stages", {}))
        stage_rows.append(
            f'<tr><td class="host">{esc(r["host"])}</td>'
            f'<td class="C">{rep}</td><td class="C">{tgt}</td><td class="C">{cut}</td>'
            f'<td>{status_badge(r["cat"])}</td></tr>')

    desc_rows = "\n".join(
        f'<tr><td class="host">{esc(r["host"])}</td><td class="mono">{esc(r["ip"])}</td>'
        f'<td>{status_badge("desc")}</td>'
        f'<td>{esc(reasons.get(r["host"], r["comments"] or "Removed from scope."))}</td></tr>'
        for r in rows if r["cat"] == "desc") or \
        '<tr><td colspan="4" class="muted" style="text-align:center">No hosts descoped</td></tr>'

    owner_cls = {"concierto": "c", "client": "k"}
    pend_rows = "\n".join(
        f'<tr><td class="C">{i}</td><td class="host">{esc(p.get("host"))}</td>'
        f'<td>{esc(p.get("action"))}</td>'
        f'<td><span class="own {owner_cls.get(str(p.get("owner", "")).lower(), "c")}">{esc(p.get("owner"))}</span></td>'
        f'<td>{esc(p.get("next_step"))}</td></tr>'
        for i, p in enumerate(pending, 1)) or \
        '<tr><td colspan="5" class="muted" style="text-align:center">No open actions</td></tr>'

    values = {
        "@@TITLE@@": esc(cfg.get("report_title", "Migration Status Report")),
        "@@SUBTITLE@@": esc(cfg.get("report_subtitle", "Cloud migration progress for client review")),
        "@@CLIENT@@": esc(client_name),
        "@@AS_OF@@": esc(cfg.get("as_of", date.today().strftime("%B %d, %Y"))),
        "@@LEFT_LOGOS@@": "\n      ".join(left_logos),
        "@@RIGHT_LOGO@@": right_logo,
        "@@KPIS@@": kpis,
        "@@PCT@@": str(pct),
        "@@ACTIVE@@": str(active),
        "@@DONE_DEG@@": str(done_deg),
        "@@LEGEND@@": legend,
        "@@HIGHLIGHTS@@": "\n            ".join(hl_items),
        "@@TOTAL@@": str(total),
        "@@DONE@@": str(done),
        "@@PEND@@": str(pend),
        "@@DESC@@": str(desc),
        "@@PENDING_COUNT@@": str(len(pending)),
        "@@VM_ROWS@@": vm_rows,
        "@@STAGE_ROWS@@": "\n".join(stage_rows),
        "@@DESC_ROWS@@": desc_rows,
        "@@PENDING_ROWS@@": pend_rows,
    }
    return fill(TEMPLATE, values)


# ---------------------------------------------------------------------------
# HTML template (frame design). Placeholders are @@NAME@@.
# ---------------------------------------------------------------------------
TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>@@TITLE@@ | @@CLIENT@@</title>
<link href="https://fonts.googleapis.com/css2?family=Poppins:wght@400;600;700;800&display=swap" rel="stylesheet">
<style>
:root{--navy:#00214D;--blue:#4812A2;--acc:#0087C6;--bdr:#E1E3EE;--bg:#F5F6FB;--bg2:#EDEFF7;
--text:#1B1730;--text2:#5C5B76;--text3:#8E8DA8;--green:#2E8B72;--gl:#E4F3EE;--amb:#B0790F;--al:#FDF2DA;--sh1:0 1px 3px rgba(30,20,70,.07);--sh2:0 3px 12px rgba(30,20,70,.10);
--grad-brand:linear-gradient(120deg,#CF00CF 0%,#4812A2 52%,#0087C6 100%);--grad-head:linear-gradient(120deg,#4812A2 0%,#00214D 82%)}
*{box-sizing:border-box;margin:0;padding:0}
html,body{height:100%}
body{display:flex;flex-direction:column;font-family:'Poppins','Segoe UI',Arial,sans-serif;background:var(--bg);color:var(--text);font-size:12px;overflow:hidden}
button{font:inherit;color:inherit;cursor:pointer}
.hdr{position:relative;flex:none;background:#fff;border-bottom:1px solid var(--bdr);height:64px;display:flex;align-items:center;justify-content:space-between;padding:0 24px;z-index:300;box-shadow:0 2px 14px rgba(30,20,70,.07)}
.hdr::after{content:'';position:absolute;left:0;right:0;bottom:-1px;height:2px;background:var(--grad-brand)}
.hdr-logos{display:flex;align-items:center;gap:14px;padding-right:14px;border-right:1px solid var(--bdr)}
.hdr-logos img{height:34px;width:auto;object-fit:contain}
.hdr-title{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);text-align:center;white-space:nowrap;pointer-events:none}
.hdr-title b{display:block;font-size:14px;color:var(--text2);font-weight:700}
.hdr-title span{display:block;font-size:10px;color:var(--text3)}
.hdr-right{display:flex;align-items:center;gap:14px}
.hdr-right img{height:40px;width:auto}
.print-btn{background:#fff;color:var(--blue);border:1.5px solid var(--bdr);font-size:11px;font-weight:700;padding:6px 14px;border-radius:7px}
.layout{flex:1;min-height:0;display:flex}
.sidebar{width:244px;flex-shrink:0;background:#fff;border-right:1px solid var(--bdr);overflow-y:auto;padding:12px 0}
.nav-sec{padding:14px 18px 8px;font-size:9px;font-weight:800;color:var(--text3);text-transform:uppercase;letter-spacing:1.1px}
.nav-item{display:flex;align-items:center;gap:10px;width:100%;text-align:left;border:0;background:transparent;padding:9px 16px;font-size:11.5px;font-weight:600;color:var(--text2);border-left:3px solid transparent}
.nav-item:hover{background:var(--bg2);color:var(--text)}
.nav-item.active{color:#fff;border-left-color:#CF00CF;background:linear-gradient(95deg,#6D28C9,#4812A2 60%,#3A0E86)}
.nav-icon{width:24px;height:24px;border-radius:7px;display:flex;align-items:center;justify-content:center;font-size:12px;color:#fff;flex-shrink:0}
.nav-lbl{flex:1}
.nav-count{font-size:9px;background:var(--bg2);border-radius:10px;padding:1px 8px;font-weight:700;color:var(--text2)}
.nav-item.active .nav-count{background:rgba(255,255,255,.24);color:#fff}
.content{flex:1;min-width:0;overflow-y:auto;padding:22px 28px 40px}
.wrap{max-width:1240px;margin:0 auto}
.sheet{display:none}.sheet.active{display:block}
.shdr{position:relative;overflow:hidden;background:var(--grad-head);border-radius:12px;padding:16px 24px;margin-bottom:16px;display:flex;align-items:center;justify-content:space-between;gap:16px;box-shadow:var(--sh2)}
.shdr-title{font-size:18px;font-weight:800;color:#fff}
.shdr-sub{font-size:11px;color:rgba(255,255,255,.78);margin-top:3px;max-width:820px;line-height:1.5}
.shdr-pill{font-size:10.5px;font-weight:700;color:#fff;background:rgba(255,255,255,.15);border:1px solid rgba(255,255,255,.18);border-radius:20px;padding:4px 13px;white-space:nowrap}
.fbar{display:flex;flex-wrap:wrap;gap:8px 10px;align-items:center;margin-bottom:12px}
.seg{display:inline-flex;background:var(--bg2);border:1px solid var(--bdr);border-radius:8px;padding:2px;gap:2px}
.seg button{border:0;background:transparent;font-size:10.5px;font-weight:700;color:var(--text2);padding:5px 12px;border-radius:6px}
.seg button[aria-pressed=true]{background:#fff;color:var(--blue);box-shadow:var(--sh1)}
.seg button em{font-style:normal;font-size:9.5px;font-weight:800;background:var(--bg2);border-radius:9px;padding:0 7px}
.seg button[aria-pressed=true] em{background:var(--blue);color:#fff}
.srch{border:1.5px solid var(--bdr);border-radius:7px;padding:6px 12px;font-size:11px;font-family:inherit;outline:none;width:230px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-bottom:14px}
.kpi{position:relative;overflow:hidden;text-align:left;background:#fff;border:1px solid var(--bdr);border-radius:12px;padding:15px 16px 14px 19px;box-shadow:var(--sh1);cursor:pointer;width:100%;border-top:0;border-right:0;border-bottom:0}
.kpi::before{content:'';position:absolute;left:0;top:0;bottom:0;width:5px;background:var(--kc)}
.kpi .lbl{font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:.5px;color:var(--text2)}
.kpi .v{font-size:28px;font-weight:800;color:var(--navy);margin-top:4px}
.kpi .h{font-size:10.5px;color:var(--text3);margin-top:4px}
.grid2{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.2fr);gap:14px;margin-bottom:14px}
.card{background:#fff;border:1px solid var(--bdr);border-radius:12px;padding:16px 18px;box-shadow:var(--sh1)}
.card-h{font-size:12px;font-weight:800;color:var(--navy);margin-bottom:12px;text-transform:uppercase;letter-spacing:.4px}
.donut-wrap{display:flex;align-items:center;gap:22px;flex-wrap:wrap}
.donut{width:170px;height:170px;border-radius:50%;position:relative;flex:none}
.donut::after{content:'';position:absolute;inset:26px;background:#fff;border-radius:50%}
.donut-ctr{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;z-index:1}
.donut-ctr b{font-size:28px;font-weight:800;color:var(--navy)}
.donut-ctr span{font-size:10px;color:var(--text2);font-weight:600}
.legend{display:grid;gap:9px;font-size:11.5px;color:var(--text2);flex:1;min-width:180px}
.legend div{display:flex;align-items:center;gap:8px}
.legend i{width:10px;height:10px;border-radius:3px;display:inline-block}
.legend b{margin-left:auto;color:var(--navy)}
.hl-list{list-style:none;display:grid;gap:10px}
.hl-list li{display:flex;gap:12px;align-items:flex-start;font-size:11.5px;line-height:1.5;padding:10px 12px;border:1px solid var(--bdr);border-radius:10px;background:var(--bg)}
.tick{flex:none;width:22px;height:22px;border-radius:50%;display:inline-flex;align-items:center;justify-content:center;font-size:11px;font-weight:800}
.tick.ok{background:var(--gl);color:var(--green)}.tick.pend{background:var(--al);color:var(--amb)}.tick.desc{background:#ECEEF4;color:var(--text2)}
.tbl-wrap{background:#fff;border:1px solid var(--bdr);border-radius:12px;overflow:hidden;box-shadow:var(--sh1);margin-bottom:14px}
.tbl-top{padding:10px 16px;border-bottom:1px solid var(--bdr);background:var(--bg);font-size:11.5px;font-weight:800;color:var(--navy)}
.tbl-scroll{overflow:auto}
table.dt{width:100%;border-collapse:collapse;font-size:11.5px}
.dt thead tr{background:linear-gradient(180deg,var(--blue),var(--navy))}
.dt th{padding:10px 12px;text-align:left;font-size:10px;font-weight:700;color:#fff;white-space:nowrap}
.dt th.C,.dt td.C{text-align:center}
.dt tbody tr:nth-child(even){background:#F8FAFD}
.dt tbody tr:hover{background:#EEF1FA}.dt tbody tr.grand-total{font-weight:800;background:#E8EEF9;border-top:2px solid #1D4ED8}.dt tbody tr.grand-total td{color:#0B1F4F}
.dt tbody tr[hidden]{display:none}
.dt td{padding:9px 12px;border-bottom:1px solid #EBF0FA;vertical-align:top;line-height:1.45}
.dt tbody tr:last-child td{border-bottom:none}
.dt td.host{font-weight:700;color:var(--navy);white-space:nowrap}
.mono{font-family:ui-monospace,Consolas,monospace;font-size:11px;white-space:nowrap}
.muted{color:var(--text3)}
.st{display:inline-flex;align-items:center;gap:6px;padding:2px 11px 2px 9px;border-radius:999px;font-size:10px;font-weight:800;white-space:nowrap}
.st::before{content:'';width:6px;height:6px;border-radius:50%;background:currentColor}
.st-done{background:var(--gl);color:var(--green)}.st-pend{background:var(--al);color:var(--amb)}.st-desc{background:#ECEEF4;color:var(--text2)}
.chk{font-size:14px;font-weight:800}.chk.y{color:var(--green)}.chk.o{color:var(--amb)}.chk.n{color:var(--text3)}
.own{display:inline-block;padding:2px 10px;border-radius:6px;font-size:10.5px;font-weight:700}
.own.c{background:#EEE9FB;color:var(--blue)}.own.k{background:#F6E6FB;color:#8A1A8A}
.note{font-size:10.5px;color:var(--text2);margin-top:8px;line-height:1.5}
@media(max-width:860px){body{overflow:auto}.layout{flex-direction:column}.sidebar{width:auto;display:flex;overflow-x:auto;padding:6px}.nav-sec,.nav-count{display:none}.nav-item{width:auto;white-space:nowrap}.grid2{grid-template-columns:1fr}.hdr-title{display:none}}
@media print{@page{size:A4 landscape;margin:9mm}*{-webkit-print-color-adjust:exact;print-color-adjust:exact}html,body{height:auto;overflow:visible}body{display:block}
.sidebar,.print-btn,.fbar{display:none!important}.layout{display:block}.content{overflow:visible}.sheet{display:block!important;page-break-before:always}.kpis{grid-template-columns:repeat(4,1fr)}.grid2{grid-template-columns:1fr 1fr}}
</style>
</head>
<body>
<header class="hdr">
  <div class="hdr-logos">
      @@LEFT_LOGOS@@
  </div>
  <div class="hdr-title"><b>@@TITLE@@</b><span>@@SUBTITLE@@</span></div>
  <div class="hdr-right">
    @@RIGHT_LOGO@@
    <button class="print-btn" id="btn-print">Print</button>
  </div>
</header>

<div class="layout">
  <nav class="sidebar">
    <div class="nav-sec">Report</div>
    <button class="nav-item active" data-sheet="summary"><span class="nav-icon" style="background:linear-gradient(135deg,#4812A2,#00214D)">&#9673;</span><span class="nav-lbl">1. Overall Summary</span></button>
    <div class="nav-sec">2. Migration Status</div>
    <button class="nav-item" data-sheet="vm"><span class="nav-icon" style="background:linear-gradient(135deg,#0087C6,#00214D)">&#9635;</span><span class="nav-lbl">2.1 VM-Level Status</span><span class="nav-count">@@TOTAL@@</span></button>
    <button class="nav-item" data-sheet="stages"><span class="nav-icon" style="background:linear-gradient(135deg,#36A287,#2E8B72)">&#10003;</span><span class="nav-lbl">2.2 Migration Stages</span><span class="nav-count">@@TOTAL@@</span></button>
    <button class="nav-item" data-sheet="descoped"><span class="nav-icon" style="background:linear-gradient(135deg,#8E8DA8,#5C5B76)">&ndash;</span><span class="nav-lbl">2.3 Descoped</span><span class="nav-count">@@DESC@@</span></button>
    <button class="nav-item" data-sheet="pending"><span class="nav-icon" style="background:linear-gradient(135deg,#FCB43F,#F36C24)">!</span><span class="nav-lbl">2.4 Pending by Owner</span><span class="nav-count">@@PENDING_COUNT@@</span></button>
  </nav>

  <main class="content">
    <section class="sheet active" id="summary"><div class="wrap">
      <div class="shdr"><div><div class="shdr-title">1. Overall Summary</div>
        <div class="shdr-sub">Current state of @@TOTAL@@ hosts in the migration inventory. @@ACTIVE@@ are in active scope and @@DESC@@ descoped. Select a card to open its detail section.</div></div>
        <span class="shdr-pill">Status as of @@AS_OF@@</span></div>
      <div class="kpis">@@KPIS@@</div>
      <div class="grid2">
        <div class="card"><div class="card-h">Progress across active hosts</div>
          <div class="donut-wrap">
            <div class="donut" style="background:conic-gradient(#36A287 0 @@DONE_DEG@@deg,#FCB43F @@DONE_DEG@@deg 360deg)">
              <div class="donut-ctr"><b>@@PCT@@%</b><span>@@DONE@@ of @@ACTIVE@@ complete</span></div></div>
            <div class="legend">@@LEGEND@@</div>
          </div></div>
        <div class="card"><div class="card-h">Key highlights</div>
          <ul class="hl-list">
            @@HIGHLIGHTS@@
          </ul></div>
      </div>
    </div></section>

    <section class="sheet" id="vm"><div class="wrap">
      <div class="shdr"><div><div class="shdr-title">2.1 VM-Level Status</div>
        <div class="shdr-sub">Migration status of each host, with IP address, target AWS resource, and comments from the tracker.</div></div>
        <span class="shdr-pill">@@TOTAL@@ hosts</span></div>
      <div class="fbar">
        <div class="seg" id="vm-filters">
          <button data-filter="all" aria-pressed="true">All <em>@@TOTAL@@</em></button>
          <button data-filter="done" aria-pressed="false">Completed <em>@@DONE@@</em></button>
          <button data-filter="pend" aria-pressed="false">In Progress <em>@@PEND@@</em></button>
          <button data-filter="desc" aria-pressed="false">Descoped <em>@@DESC@@</em></button>
        </div>
        <input class="srch" id="srch-vm" type="search" placeholder="Search host or IP">
      </div>
      <div class="tbl-wrap"><div class="tbl-top">VM-level migration status</div><div class="tbl-scroll">
        <table class="dt" id="tbl-vm"><thead><tr><th>Host Name</th><th>IP Address</th><th>Migration Status</th><th>AWS Resource</th><th>Comments</th></tr></thead>
        <tbody>
        @@VM_ROWS@@
        </tbody></table></div></div>
    </div></section>

    <section class="sheet" id="stages"><div class="wrap">
      <div class="shdr"><div><div class="shdr-title">2.2 Migration Stage Tracker</div>
        <div class="shdr-sub">Progress of each host through replication, target provisioning, and cutover.</div></div>
        <span class="shdr-pill">Stage view</span></div>
      <div class="tbl-wrap"><div class="tbl-top">Stage progress by host</div><div class="tbl-scroll">
        <table class="dt"><thead><tr><th>Host Name</th><th class="C">Replication</th><th class="C">Target Provisioned</th><th class="C">Cutover</th><th>Overall</th></tr></thead>
        <tbody>
        @@STAGE_ROWS@@
        </tbody></table></div></div>
      <p class="note">&#10003; done &nbsp;&middot;&nbsp; &#9679; open &nbsp;&middot;&nbsp; &ndash; not applicable or not recorded in the tracker.</p>
    </div></section>

    <section class="sheet" id="descoped"><div class="wrap">
      <div class="shdr"><div><div class="shdr-title">2.3 Descoped Hosts</div>
        <div class="shdr-sub">Hosts removed from the current migration scope. They are excluded from progress calculations.</div></div>
        <span class="shdr-pill">@@DESC@@ host(s)</span></div>
      <div class="tbl-wrap"><div class="tbl-top">Descoped hosts</div><div class="tbl-scroll">
        <table class="dt"><thead><tr><th>Host Name</th><th>IP Address</th><th>Status</th><th>Reason</th></tr></thead>
        <tbody>
        @@DESC_ROWS@@
        </tbody></table></div></div>
    </div></section>

    <section class="sheet" id="pending"><div class="wrap">
      <div class="shdr"><div><div class="shdr-title">2.4 Pending Items and Ownership</div>
        <div class="shdr-sub">Open actions that block completion, with the party responsible for each.</div></div>
        <span class="shdr-pill">@@PENDING_COUNT@@ open action(s)</span></div>
      <div class="tbl-wrap"><div class="tbl-top">Open actions</div><div class="tbl-scroll">
        <table class="dt"><thead><tr><th class="C">#</th><th>Host</th><th>Pending Action</th><th>Owner</th><th>Next Step</th></tr></thead>
        <tbody>
        @@PENDING_ROWS@@
        </tbody></table></div></div>
      <p class="note">Owners are indicative and should be confirmed with the client before this report is shared.</p>
    </div></section>
  </main>
</div>

<script>
(function(){
  const $=(s,r=document)=>r.querySelector(s), $$=(s,r=document)=>Array.from(r.querySelectorAll(s));
  let vmFilter='all';
  function showSheet(id){
    if(!document.getElementById(id)) id='summary';
    $$('.sheet').forEach(s=>s.classList.toggle('active',s.id===id));
    $$('.nav-item').forEach(b=>b.classList.toggle('active',b.dataset.sheet===id));
    $('.content').scrollTop=0;
  }
  function applyVM(){
    const q=($('#srch-vm').value||'').trim().toLowerCase();
    $$('#tbl-vm tbody tr').forEach(tr=>{
      tr.hidden=!((vmFilter==='all'||tr.dataset.st===vmFilter)&&(!q||tr.textContent.toLowerCase().includes(q)));
    });
    $$('#vm-filters button').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.filter===vmFilter)));
  }
  document.addEventListener('click',e=>{
    const f=e.target.closest('#vm-filters button');
    if(f){vmFilter=f.dataset.filter;applyVM();return;}
    const n=e.target.closest('[data-sheet]');
    if(n){vmFilter=n.dataset.filter||'all';applyVM();showSheet(n.dataset.sheet);return;}
    if(e.target.closest('#btn-print'))window.print();
  });
  $('#srch-vm').addEventListener('input',applyVM);
  applyVM();
})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------
def validate_config(cfg: dict) -> None:
    for host, stages in cfg.get("stages", {}).items():
        for key, val in stages.items():
            if key not in ("replication", "target", "cutover"):
                sys.exit(f"ERROR: config stages.{host}: unknown stage '{key}'")
            if val not in VALID_STAGE_VALUES:
                sys.exit(f"ERROR: config stages.{host}.{key} = {val!r}; "
                         f"use one of {sorted(VALID_STAGE_VALUES)}")


def settings_from_args(args) -> tuple:
    """Positional files are read in this order: csv, concierto, partner(s)..., client, output."""
    csv_path, concierto, *partners, client_logo, out = args.files

    cfg, base_dir = {}, Path.cwd()
    if args.config:
        config_path = Path(args.config).resolve()
        if not config_path.exists():
            sys.exit(f"ERROR: config not found: {config_path}")
        try:
            cfg = json.loads(config_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            sys.exit(f"ERROR: invalid JSON in {config_path}: {e}")
        base_dir = config_path.parent
        validate_config(cfg)

    cfg["concierto_logo"] = concierto
    if partners:
        cfg["partners"] = [{"name": name_from_file(p), "logo": p} for p in partners]
    cfg["client"] = {
        "name": args.client_name or name_from_file(client_logo),
        "logo": client_logo,
    }
    if args.title:
        cfg["report_title"] = args.title
    if args.subtitle:
        cfg["report_subtitle"] = args.subtitle
    if args.as_of:
        cfg["as_of"] = args.as_of

    return Path(csv_path), Path(out), cfg, base_dir


# ===========================================================================
# AWS MGN dashboard (used when the input is an MGN export)
# ===========================================================================
REPL_STATES = {"STOPPED", "STALLED", "INITIAL_SYNC", "INITIATING", "CONTINUOUS"}
CAT_ORDER = ["ready", "sync", "stall", "stop"]
CAT_LABEL = {"ready": "Ready", "sync": "Syncing", "stall": "Stalled", "stop": "Stopped",
             "cut": "Cutover completed"}
CAT_CLASS = {"ready": "st-ready", "sync": "st-sync", "stall": "st-stall", "stop": "st-stop",
             "cut": "st-ready"}
CAT_COLOR = {"ready": "#2E8B72", "sync": "#FCB43F", "stall": "#C0392B", "stop": "#8E8DA8",
             "cut": "#10B981"}


@dataclass
class MgnServer:
    name: str
    ip: str
    start: str
    sync: int
    repl: str
    life: str
    cat: str
    archived: bool = False
    os: str = "N/A"
    test_id: str = ""
    cut_id: str = ""


def os_display(raw: str) -> str:
    """Turn a raw OS string into a short name, for example:
      'Windows Server 2019 Standard version: 6.3 build: 17763 64 bit' -> 'Windows Server 2019'
      'Linux version 3.10.0-1160.el7.x86_64 (...centos.org...)'       -> 'CentOS 7'
      'Red Hat Enterprise Linux 8.6'                                   -> 'RHEL 8.6'
    """
    text = " ".join((raw or "").split())
    low = text.lower()
    if not text or text == "N/A":
        return "N/A"
    m = re.search(r"windows\s+(server\s+)?(\d{4}|\d+(\.\d+)?|xp|vista|7|8|8\.1|10|11)", low)
    if m:
        ver = m.group(2)
        if m.group(1):
            return f"Windows Server {ver}"
        return f"Windows {ver.upper() if ver in ('xp', 'vista') else ver}"
    if "windows" in low:
        return "Windows Server"
    if "centos" in low:
        m = re.search(r"\.el(\d+)", low) or re.search(r"centos[^0-9]*(\d+(\.\d+)?)", low)
        return f"CentOS {m.group(1)}" if m else "CentOS"
    m = re.search(r"red hat enterprise linux (?:server )?(\d+(\.\d+)?)", low)
    if m or "rhel" in low or "red hat enterprise" in low:
        if m:
            return f"RHEL {m.group(1)}"
        m = re.search(r"\.el(\d+)", low)
        return f"RHEL {m.group(1)}" if m else "RHEL"
    if "redhat" in low or "red hat" in low:
        m = re.search(r"\.el(\d+)", low)
        return f"RHEL {m.group(1)}" if m else "RHEL"
    if "ubuntu" in low:
        m = re.search(r"ubuntu[^0-9]*(\d+\.\d+)", low)
        return f"Ubuntu {m.group(1)}" if m else "Ubuntu"
    if "debian" in low:
        return "Debian"
    if "amazon linux" in low:
        m = re.search(r"amazon linux (?:release )?(\d+)", low)
        return f"Amazon Linux {m.group(1)}" if m else "Amazon Linux"
    if "suse" in low or "sles" in low:
        return "SUSE Linux"
    if "linux" in low:
        return "Linux"
    return text[:60]


def os_family(os_name: str) -> str:
    s = (os_name or "").lower()
    if "windows" in s:
        return "Windows"
    if any(k in s for k in ("linux", "centos", "rhel", "red hat", "ubuntu", "debian", "suse")):
        return "Linux"
    return "Other"


LAUNCH_CUT_DONE = {"CUTOVER", "CUTOVER_COMPLETED", "FINALIZED"}
LAUNCH_CUT_PROGRESS = {"CUTTING_OVER"}


TEST_LAUNCH_LIFECYCLES = {"TESTING", "READY_FOR_CUTOVER"}


def launch_test_key(s) -> str:
    """'yes' when the lifecycle is Testing or Ready for cutover, otherwise 'no'."""
    return "yes" if s.life in TEST_LAUNCH_LIFECYCLES else "no"


def launch_cut_key(s) -> str:
    """Cutover status from the lifecycle: 'done', 'progress', or 'none' (YTS, yet to start)."""
    if s.life in LAUNCH_CUT_DONE or s.cat == "cut":
        return "done"
    if s.life in LAUNCH_CUT_PROGRESS:
        return "progress"
    return "none"


LAUNCH_TEST_LABEL = {"yes": "Launched", "no": "Not launched"}
LAUNCH_CUT_LABEL = {"done": "Cutover completed", "progress": "Cutover in progress", "none": "YTS"}
LAUNCH_CUT_CLASS = {"done": "st-ready", "progress": "st-sync", "none": "st-stop"}


def mgn_repl_label(s) -> str:
    return REPL_LABEL.get(s.repl, s.repl.replace("_", " ").title())


def mgn_categorize(sync: int, repl: str, life: str = "") -> str:
    if repl == "STALLED" and life == "CUTTING_OVER":
        # After cutover the source agent stops replicating, so MGN shows STALLED
        # while the lifecycle is still CUTTING_OVER. Treat as Cutover completed.
        return "cut"
    if repl == "STOPPED":
        return "stop"
    if repl == "STALLED":
        return "stall"
    if repl == "CONTINUOUS" and sync >= 100:
        return "ready"
    return "sync"


def _norm(name: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", name.upper())


def is_mgn_header(fields: list) -> bool:
    """True when a row is the MGN header: starts with SERVER and names replication or sync columns."""
    keys = [_norm(x) for x in fields]
    return bool(keys) and keys[0] == "SERVER" and any(k.startswith(("REPLICATION", "SYNC")) for k in keys)


def mgn_parse(path: Path) -> dict:
    """Return {server_name: MgnServer} in export order.

    Columns are located by their header names (SERVER, SOURCE_IP, REPLICATION_START,
    SYNC%/SYNC_PERCENT, REPLICATION, LIFECYCLE). Extra columns such as OS are ignored.
    Files without a header (the short form: SERVER SYNC% REPLICATION) are also accepted.
    """
    servers = {}
    cols = None
    for lineno, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        t = split_fields(line)
        if not t or "$" in line:
            continue
        if cols is None and is_mgn_header(t):
            keys = [_norm(x) for x in t]
            def find(*names):
                for nm in names:
                    if nm in keys:
                        return keys.index(nm)
                return None
            cols = {"name": find("SERVER"), "archived": find("ARCHIVED"),"os": find("OS", "OSNAME", "OPERATINGSYSTEM"),
                    "test": find("TESTINSTANCEID", "TESTID"), "cut": find("CUTOVERINSTANCEID", "CUTOVERID"),
                    "ip": find("SOURCEIP", "IP", "IPADDRESS"),
                    "start": find("REPLICATIONSTART", "STARTDATETIME", "START"),
                    "sync": find("SYNCPERCENT", "SYNC"), "repl": find("REPLICATION"),
                    "life": find("LIFECYCLE", "LAUNCHSTATUS"),
                    "archived": find("ARCHIVED")}
            if cols["sync"] is None or cols["repl"] is None:
                sys.exit(f"ERROR: {path}: header needs SYNC% and REPLICATION columns")
            continue
        if cols is not None:
            need = max(i for i in cols.values() if i is not None)
            if len(t) <= need or cols["name"] is None:
                print(f"WARNING: skipped line {lineno} (incomplete row): {line.strip()}", file=sys.stderr)
                continue
            name = t[cols["name"]]
            sync_tok = t[cols["sync"]]
            repl = t[cols["repl"]]
            life = t[cols["life"]] if cols["life"] is not None and cols["life"] < len(t) else ""
            ip = t[cols["ip"]] if cols["ip"] is not None and cols["ip"] < len(t) else "N/A"
            os_val = os_display(t[cols["os"]]) if cols.get("os") is not None and cols["os"] < len(t) else "N/A"
            test_val = t[cols["test"]] if cols.get("test") is not None and cols["test"] < len(t) else ""
            cut_val = t[cols["cut"]] if cols.get("cut") is not None and cols["cut"] < len(t) else ""
            start_raw = t[cols["start"]] if cols["start"] is not None and cols["start"] < len(t) else "N/A"
            archived_val = False
            if (
                cols.get("archived") is not None
                and cols["archived"] < len(t)
            ):
                archived_val = (
                    t[cols["archived"]].strip().lower() == "true"
                )
        else:
            # No header: name, sync, replication (short form used for previous exports)
            idx = next((i for i, x in enumerate(t) if x.endswith("%") and i >= 1), None)
            if idx is None or idx + 1 >= len(t):
                print(f"WARNING: skipped line {lineno} (incomplete row): {line.strip()}", file=sys.stderr)
                continue
            name, sync_tok, repl = t[0], t[idx], t[idx + 1]
            life = t[idx + 2] if idx + 2 < len(t) else ""
            ip, start_raw, os_val, test_val, cut_val = "N/A", "N/A", "N/A", "", ""
        try:
            sync = int(float(sync_tok.rstrip("%")))
        except ValueError:
            print(f"WARNING: skipped line {lineno} (bad SYNC%): {line.strip()}", file=sys.stderr)
            continue
        start = "N/A" if start_raw == "N/A" else start_raw[:16].replace("T", " ")
        s = MgnServer(name, ip, start, sync, repl, life, mgn_categorize(sync, repl, life), archived_val,os_val,
                      test_val.strip(), cut_val.strip())
        servers[s.name] = s
    if not servers:
        sys.exit(f"ERROR: no server rows found in {path}")
    return servers


def looks_like_image(data: bytes) -> bool:
    head = data[:16].lstrip()
    return (data.startswith(b"\x89PNG") or data.startswith(b"\xff\xd8") or data.startswith(b"GIF8")
            or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")
            or head.startswith(b"<svg") or head.startswith(b"<?xml"))


_BLANK_PNG = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=")


def mgn_data_uri(path_str: str) -> str:
    """Embed a logo. A missing file gives a warning and a blank placeholder, so the report still builds."""
    p = Path(path_str)
    if not p.exists():
        print(f"WARNING: logo not found, left blank: {p}", file=sys.stderr)
        return _BLANK_PNG
    data = p.read_bytes()
    if not looks_like_image(data):
        print(f"WARNING: {p} is not an image (it may have been overwritten by a report). "
              f"Left blank; use the original logo file.", file=sys.stderr)
        return _BLANK_PNG
    mime = mimetypes.guess_type(p.name)[0] or "image/png"
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


def fmt_sync_cell(sync: int) -> str:
    return (f'<span class="pct"><span class="bar"><i style="width:{sync}%"></i></span>'
            f'{sync}%</span>')


REPL_LABEL = {"CONTINUOUS": "Continuous", "INITIAL_SYNC": "Initial sync", "BACKLOG": "Backlog",
              "INITIATING": "Initiating", "STALLED": "Stalled", "STOPPED": "Stopped",
              "CREATING_SNAPSHOT": "Creating snapshot"}
LAUNCH_LABEL = {"READY_FOR_TEST": "Ready for test", "NOT_READY": "Not ready"}


def repl_status(s: "MgnServer") -> str:
    return REPL_LABEL.get(s.repl, s.repl.title())


def launch_status(s: "MgnServer") -> str:
    return LAUNCH_LABEL.get(s.life, s.life.replace("_", " ").title() if s.life else "N/A")


def status_pill(cat: str) -> str:
    return f'<span class="st {CAT_CLASS[cat]}">{CAT_LABEL[cat]}</span>'


def row_all(s: MgnServer) -> str:
    start = esc(s.start) if s.start != "N/A" else '<span class="muted">N/A</span>'
    day = s.start[:10] if s.start != "N/A" else "none"
    archived_attr = "true" if getattr(s, "archived", False) else "false"
    os_attr = esc(s.os or "N/A")
    return (f'<tr data-st="{s.cat}" data-archived="{archived_attr}" data-repl="{esc(s.repl)}" data-life="{esc(s.life)}" data-date="{esc(day)}" data-os="{os_attr}">'
            f'<td class="host">{esc(s.name)}</td><td>{esc(s.os)}</td>'
            f'<td class="mono">{esc(s.ip)}</td><td>{start}</td>'
            f'<td>{fmt_sync_cell(s.sync)}</td><td>{esc(repl_status(s))}</td>'
            f'<td>{esc(launch_status(s))}</td><td>{status_pill(s.cat)}</td></tr>')


def row_attention(s: MgnServer) -> str:
    start = esc(s.start) if s.start != "N/A" else '<span class="muted">N/A</span>'
    return (f'<tr><td class="host">{esc(s.name)}</td><td>{esc(s.os)}</td><td class="mono">{esc(s.ip)}</td>'
            f'<td>{start}</td><td class="C">{s.sync}%</td><td>{esc(repl_status(s))}</td>'
            f'<td>{esc(launch_status(s))}</td><td>{status_pill(s.cat)}</td></tr>')


def mgn_date_groups(cur: dict) -> list:
    """[(date, {total, ready, sync, stall, stop}), ...] in date order; 'No start date' last."""
    days = {}
    for s in cur.values():
        key = s.start[:10] if s.start != "N/A" else "No start date"
        d = days.setdefault(key, {"total": 0, "ready": 0, "sync": 0, "stall": 0, "stop": 0, "cut": 0})
        d["total"] += 1
        d[s.cat] += 1
    dated = sorted(k for k in days if k != "No start date")
    order = dated + (["No start date"] if "No start date" in days else [])
    return [(k, days[k]) for k in order]


def mgn_date_html(cur: dict, groups: list) -> tuple:
    """Return (summary_html, datewise_rows_html, number_of_days) for the date-wise view.

    Summary: stacked daily bars (ready / syncing / stalled / stopped per start date),
    a conversion funnel, and a full-width insights card.
    """
    COL = {"ready": "#2E8B72", "sync": "#0087C6", "stall": "#C0392B", "stop": "#8E8DA8"}
    NAME = {"ready": "Ready", "sync": "Syncing", "stall": "Stalled", "stop": "Stopped"}
    dated = [(k, v) for k, v in groups if k != "No start date"]
    no_date = next((v["total"] for k, v in groups if k == "No start date"), 0)
    max_day = max((v["total"] for _, v in groups), default=1)
    total = len(cur)
    archived_servers = [s for s in cur.values() if s.archived ]
    active_servers = [s for s in cur.values() if not s.archived ]
    archived_count = len(archived_servers)
    active_count = len(active_servers)
    ready = sum(1 for s in cur.values() if s.cat == "ready")
    stopped = sum(1 for s in cur.values() if s.cat == "stop")

    # 1. Stacked daily bars drawn as an SVG chart with axes (y = servers, x = start date)
    import math as _m
    W, H, L, R, T, B = 640, 320, 56, 16, 20, 78
    PW, PH = W - L - R, H - T - B
    n = max(len(groups), 1)
    y_top = max(5, int(_m.ceil(max_day / 5.0) * 5))
    step = y_top / 5
    ticks = "".join(
        f'<line x1="{L}" x2="{W - R}" y1="{T + PH - i * step / y_top * PH:.1f}" '
        f'y2="{T + PH - i * step / y_top * PH:.1f}" stroke="#E6E9F4"/>'
        f'<text x="{L - 8}" y="{T + PH - i * step / y_top * PH + 4:.1f}" text-anchor="end" '
        f'font-size="11" fill="#5C5B76">{int(i * step)}</text>'
        for i in range(6))
    slot = PW / n
    bw = min(44, slot * 0.6)
    bars = ""
    for idx, (k, v) in enumerate(groups):
        cx = L + slot * idx + slot / 2
        base = T + PH
        label_key = k if k != "No start date" else "none"
        seg_y = base
        for c in ("ready", "sync", "stall", "stop"):
            if not v[c]:
                continue
            h = v[c] / y_top * PH
            seg_y -= h
            bars += (f'<rect x="{cx - bw / 2:.1f}" y="{seg_y:.1f}" width="{bw:.1f}" height="{h:.1f}" '
                     f'fill="{COL[c]}"><title>{esc(k)} - {NAME[c]}: {v[c]}</title></rect>')
        bars += (f'<text x="{cx:.1f}" y="{seg_y - 5:.1f}" text-anchor="middle" font-size="11" '
                 f'font-weight="700" fill="#00214D">{v["total"]}</text>')
        xl = esc(k)
        bars += (f'<text transform="translate({cx:.1f},{base + 14}) rotate(-40)" text-anchor="end" '
                 f'font-size="10.5" fill="#1B1730">{xl}</text>')
        bars = bars  # hit area for filtering
        bars += (f'<rect data-sheet="all" data-filter="date:{esc(label_key)}" style="cursor:pointer" '
                 f'x="{L + slot * idx:.1f}" y="{T}" width="{slot:.1f}" height="{PH}" fill="transparent">'
                 f'<title>Show {esc(k)} in All Servers</title></rect>')
    axes = (f'<line x1="{L}" x2="{L}" y1="{T}" y2="{T + PH}" stroke="#8E8DA8"/>'
            f'<line x1="{L}" x2="{W - R}" y1="{T + PH}" y2="{T + PH}" stroke="#8E8DA8"/>')
    ytitle = (f'<text transform="translate(14,{T + PH / 2:.1f}) rotate(-90)" text-anchor="middle" '
              f'font-size="11" font-weight="700" fill="#5C5B76">Servers</text>')
    xtitle = (f'<text x="{L + PW / 2:.1f}" y="{H - 4}" text-anchor="middle" font-size="11" '
              f'font-weight="700" fill="#5C5B76">Replication start date (UTC, yyyy-mm-dd)</text>')
    svg = (f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" aria-label="Servers started per day by status">'
           f'{ticks}{axes}{bars}{ytitle}{xtitle}</svg>')
    legend = "".join(f'<span><i style="background:{COL[c]}"></i>{NAME[c]}</span>' for c in COL)
    date_card = ('<div class="card col-card"><div class="card-h">Servers started per day, by status</div>'
                 f'{svg}'
                 f'<div class="col-legend">{legend}</div>'
                 '<div class="chart-foot">Click a bar to view its servers in All Servers.</div></div>')

    # 2. Conversion funnel: started -> replicating -> ready for test
    replicating = total - stopped
    steps = [("Servers in export", total, "#4812A2"),
             ("Replicating (not stopped)", replicating, "#0087C6"),
             ("Ready for test", ready, "#2E8B72")]
    bars = "".join(
        f'<div class="hbar"><span class="hb-name">{esc(name)}</span>'
        f'<span class="hb-track"><i style="width:{n / total * 100 if total else 0:.1f}%;background:{color}"></i></span>'
        f'<b>{n} ({round(n / total * 100) if total else 0}%)</b></div>'
        for name, n, color in steps)
    funnel_card = ('<div class="card"><div class="card-h">Conversion funnel</div>'
                   f'<div class="hbars">{bars}</div>'
                   '<div class="chart-foot">Share of all servers at each stage.</div></div>')

    # 3. Insights
    items = []
    if dated:
        first, last = dated[0][0], dated[-1][0]
        top = max(v["total"] for _, v in dated)
        busiest = [k for k, v in dated if v["total"] == top]
        avg = len([s for s in cur.values() if s.start != "N/A"]) / len(dated)
        latest = max(s.start for s in cur.values() if s.start != "N/A")
        items.append(("info", f"Replication started on {len(dated)} different days, from {first} to {last}."))
        busiest_txt = " and ".join(busiest) if len(busiest) <= 2 else f"{len(busiest)} days"
        items.append(("info", f"Busiest day: {busiest_txt} with {top} servers each."
                      if len(busiest) > 1 else f"Busiest day: {busiest[0]} with {top} servers."))
        items.append(("info", f"On average {avg:.1f} servers start replication per day."))
        items.append(("info", f"Most recent replication start: {latest} UTC."))
    items.append(("ok" if ready * 2 >= total else "warn",
                  f"{round(ready / total * 100) if total else 0}% of servers are ready for test overall."))
    items.append(("warn", f"{no_date} servers have no start date.") if no_date
                 else ("ok", "Every server has a replication start date."))
    tick_cls = {"ok": "ok", "warn": "warn", "bad": "bad", "info": "info"}
    tick_sym = {"ok": "&#10003;", "warn": "!", "bad": "!", "info": "&ndash;"}
    insights = "\n".join(
        f'<li><span class="tick {tick_cls[k]}">{tick_sym[k]}</span><span>{esc(t)}</span></li>'
        for k, t in items)
    insight_card = (f'<div class="card"><div class="card-h">Key insights</div>'
                    f'<ul class="findings">{insights}</ul></div>')

    summary_html = (f'<div class="chart-grid two">{date_card}{funnel_card}</div>'
                    f'{insight_card}')

    rows = []
    for k, v in groups:
        pct = round(v["ready"] / v["total"] * 100) if v["total"] else 0
        dk = k if k != "No start date" else "none"
        rows.append(f'<tr data-sheet="all" data-filter="date:{esc(dk)}" style="cursor:pointer"><td class="host">{esc(k)}</td><td class="C">{v["total"]}</td>'
                    f'<td class="C">{v["ready"]}</td><td class="C">{v["sync"]}</td>'
                    f'<td class="C">{v["stall"]}</td><td class="C">{v["stop"]}</td>'
                    f'<td class="C">{pct}%</td></tr>')
    grand = {key: sum(v[key] for _, v in groups) for key in ("total", "ready", "sync", "stall", "stop")}
    grand_pct = round(grand["ready"] / grand["total"] * 100) if grand["total"] else 0
    rows.append(
        '<tr class="grand-total"><td class="host">Grand Total</td>'
        f'<td class="C">{grand["total"]}</td><td class="C">{grand["ready"]}</td>'
        f'<td class="C">{grand["sync"]}</td><td class="C">{grand["stall"]}</td>'
        f'<td class="C">{grand["stop"]}</td><td class="C">{grand_pct}%</td></tr>'
    )
    return summary_html, "\n".join(rows), len(dated)



def mgn_archived_insights_html(servers: list) -> str:
    """Build day-wise column and OS-wise horizontal bar charts for archived servers."""
    day_counts = {}
    os_counts = {}
    for server in servers:
        day = server.start[:10] if server.start and server.start != "N/A" else "No start date"
        os_name = "N/A" if not server.os or server.os == "N/A" else server.os
        day_counts[day] = day_counts.get(day, 0) + 1
        os_counts[os_name] = os_counts.get(os_name, 0) + 1

    total = len(servers)
    dated_days = sorted(day for day in day_counts if day != "No start date")
    day_order = dated_days + (["No start date"] if "No start date" in day_counts else [])
    os_order = sorted(os_counts.items(), key=lambda item: (-item[1], item[0].lower()))

    # Day-wise vertical columns: dates are short labels; allow horizontal scrolling
    # when the export contains many distinct days so every column remains readable.
    chart_w = max(680, 58 * len(day_order) + 70)
    chart_h, top, bottom = 270, 24, 202
    plot_h = bottom - top
    max_day = max(day_counts.values(), default=1)
    day_svg = [f'<svg class="arch-day-svg" viewBox="0 0 {chart_w} {chart_h}" role="img" aria-label="Archived servers by replication start day">']
    for value in sorted(set(round(max_day * tick / 4) for tick in range(5))):
        y = bottom - plot_h * value / max_day
        day_svg.append(f'<line x1="48" y1="{y:.1f}" x2="{chart_w-18}" y2="{y:.1f}" stroke="#e5ebf5" stroke-width="1"/>')
        day_svg.append(f'<text x="39" y="{y+4:.1f}" text-anchor="end" font-size="10" fill="#7182a5">{value}</text>')
    slot = (chart_w - 82) / max(1, len(day_order))
    bar_w = min(34, slot * .62)
    for i, day in enumerate(day_order):
        count = day_counts[day]
        x = 55 + i * slot + (slot - bar_w) / 2
        height = (count / max_day) * (plot_h - 4)
        y = bottom - height
        share = (count / total * 100) if total else 0
        day_filter = day if day != "No start date" else "none"
        day_svg.append(f'<rect data-arch-filter="date:{esc(day_filter)}" tabindex="0" role="button" style="cursor:pointer" x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{height:.1f}" rx="4" fill="#2563eb"><title>Click to filter archived inventory: {esc(day)} - {count} servers ({share:.1f}%)</title></rect>')
        day_svg.append(f'<text x="{x+bar_w/2:.1f}" y="{max(top-5,y-6):.1f}" text-anchor="middle" font-size="10" font-weight="700" fill="#142b5e">{count}</text>')
        label = day[5:] if day != "No start date" else "No date"
        day_svg.append(f'<text data-arch-filter="date:{esc(day_filter)}" style="cursor:pointer" x="{x+bar_w/2:.1f}" y="{bottom+19}" text-anchor="middle" font-size="10" fill="#526486">{esc(label)}</text>')
    day_svg.append('</svg>')
    day_chart = ''.join(day_svg)

    # OS-wise horizontal bars suit long OS labels and make ranking easy to scan.
    os_label_w, os_plot_w = 190, 390
    os_row_h, os_top = 34, 22
    os_h = max(150, os_top + len(os_order) * os_row_h + 22)
    max_os = max((count for _, count in os_order), default=1)
    os_svg = [f'<svg class="arch-os-svg" viewBox="0 0 680 {os_h}" role="img" aria-label="Archived servers by operating system">']
    for i, (os_name, count) in enumerate(os_order):
        y = os_top + i * os_row_h
        bar_y = y + 3
        bar_width = (count / max_os) * os_plot_w
        share = (count / total * 100) if total else 0
        os_svg.append(f'<text data-arch-filter="os:{esc(os_name)}" style="cursor:pointer" x="0" y="{y+16}" font-size="11" fill="#263a60">{esc(os_name)}</text>')
        os_svg.append(f'<rect x="{os_label_w}" y="{bar_y}" width="{os_plot_w}" height="17" rx="4" fill="#edf2fb"/>')
        os_svg.append(f'<rect data-arch-filter="os:{esc(os_name)}" tabindex="0" role="button" style="cursor:pointer" x="{os_label_w}" y="{bar_y}" width="{bar_width:.1f}" height="17" rx="4" fill="#0891b2"><title>Click to filter archived inventory: {esc(os_name)} - {count} servers ({share:.1f}%)</title></rect>')
        os_svg.append(f'<text x="{os_label_w+os_plot_w+10}" y="{y+16}" font-size="11" font-weight="700" fill="#142b5e">{count} ({share:.1f}%)</text>')
    os_svg.append('</svg>')
    os_chart = ''.join(os_svg)

    insights = []
    if servers:
        if dated_days:
            peak = max(day_counts[day] for day in dated_days)
            peak_days = [day for day in dated_days if day_counts[day] == peak]
            peak_label = ", ".join(peak_days)
            insights.append(f"Busiest replication start date: {peak_label} ({peak} server{'s' if peak != 1 else ''}).")
            insights.append(f"Archived replication starts span {dated_days[0]} to {dated_days[-1]}.")
        if os_order:
            top_os, top_count = os_order[0]
            insights.append(f"Most common archived OS: {top_os} ({top_count} server{'s' if top_count != 1 else ''}, {top_count / total * 100:.1f}%).")
        no_date = day_counts.get("No start date", 0)
        if no_date:
            insights.append(f"{no_date} archived servers have no replication start date.")
        no_os = os_counts.get("N/A", 0)
        if no_os:
            insights.append(f"{no_os} archived servers have no OS value.")
    else:
        insights.append("There are currently no archived servers to summarize.")

    insight_rows = ''.join(f'<li><span class="tick info">&ndash;</span><span>{esc(item)}</span></li>' for item in insights)
    return (
        '<div class="chart-grid two archived-chart-grid">'
        '<div class="card"><div class="card-h">Archived servers by replication start day</div>'
        '<div class="arch-chart-scroll">' + day_chart + '</div>'
        '<div class="chart-foot">Vertical columns show server count per UTC start date. Click a date column to filter the archived inventory grid below. Hover for the exact count and share.</div></div>'
        '<div class="card"><div class="card-h">Archived servers by operating system</div>'
        '<div class="arch-chart-scroll">' + os_chart + '</div>'
        '<div class="chart-foot">Click an OS bar or label to filter the archived inventory grid below.</div></div>'
        '</div>'
        '<div class="card"><div class="card-h">Archived inventory insights</div>'
        f'<ul class="findings">{insight_rows}</ul></div>'
    )


# ---------------------------------------------------------------------------
# 2.8 EC2 Instance Status
# ---------------------------------------------------------------------------
EC2_STATE_CLASS = {"running": "st-ready", "stopped": "ec2-stopped", "pending": "st-sync",
                   "stopping": "st-sync", "shutting-down": "st-sync", "terminated": "st-stall"}
EC2_STATE_COLOR = {"running": "#10b981", "stopped": "#f0616d", "other": "#94a3b8"}

# Volume size bands (GB). 1 TB = 1000 GB. (css class, label used for filtering, upper limit, colour)
EC2_SIZE_BANDS = [("sz1", "Up to 200 GB", 200, "#0ea5e9"), ("sz2", "201-400 GB", 400, "#3b82f6"),
                  ("sz3", "401-600 GB", 600, "#6366f1"), ("sz4", "601-800 GB", 800, "#8b5cf6"),
                  ("sz5", "801 GB-1 TB", 1000, "#d946ef"), ("sz6", "1-5 TB", 5000, "#f59e0b"),
                  ("sz7", "Above 5 TB", float("inf"), "#be123c")]
EC2_NO_SIZE = ("sz0", "No data", 0, "#94a3b8")


def ec2_size_band(gb):
    if gb is None:
        return EC2_NO_SIZE
    return next(b for b in EC2_SIZE_BANDS if gb <= b[2])


def _ec2_rgb(hexc):
    return tuple(int(hexc[i:i + 2], 16) for i in (1, 3, 5))


def ec2_size_css():
    out = []
    for cls, _, _, col in EC2_SIZE_BANDS + [EC2_NO_SIZE]:
        r, g, b = _ec2_rgb(col)
        dark = "#%02x%02x%02x" % (int(r * .62), int(g * .62), int(b * .62))
        out.append(f".sz.{cls}{{background:rgba({r},{g},{b},.17);border-color:rgba({r},{g},{b},.55);color:{dark}}}")
    return "\n".join(out)
_EC2_DATE_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M",
                     "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M",
                     "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d %b %Y %H:%M:%S", "%d %b %Y %H:%M",
                     "%b %d, %Y %H:%M:%S", "%b %d, %Y %H:%M", "%b %d, %Y")


def ec2_parse_time(raw: str):
    """Return (display_text, 'YYYY-MM-DD' or 'none'). Launch time is IST and is shown as exported."""
    text = " ".join((raw or "").split())
    if not text or text.upper() in ("N/A", "NA", "-", "NONE", "NULL"):
        return "N/A", "none"
    clean = re.sub(r"\s*(IST|UTC)$", "", text, flags=re.I)
    clean = re.sub(r"(\d{2}:\d{2}(?::\d{2})?)(?:\.\d+)?\s*(?:Z|[+-]\d{2}:?\d{2})$", r"\1", clean)
    dt = None
    try:
        dt = datetime.fromisoformat(clean.replace("Z", ""))
    except ValueError:
        for fmt in _EC2_DATE_FORMATS:
            try:
                dt = datetime.strptime(clean, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return text, "none"
    has_time = bool(re.search(r"\d{1,2}:\d{2}", clean))
    return dt.strftime("%Y-%m-%d %H:%M:%S" if has_time else "%Y-%m-%d"), dt.strftime("%Y-%m-%d")


# (key, grid header, td css class)
EC2_COLS = [("name", "Name", ""), ("id", "Instance ID", "mono"), ("ami", "AMI ID", "mono"),
            ("itype", "Instance Type", ""), ("os", "OS Type", ""), ("arch", "Architecture", ""),
            ("vpc", "VPC ID", "mono"), ("subnet", "Subnet ID", "mono"),
            ("sg", "Security Group IDs", "mono sg"), ("ip", "Private IP", "mono"),
            ("state", "State", ""), ("az", "Availability Zone", ""),
            ("root", "Root Volume (GB)", "num"), ("ebs", "Total EBS (GB)", "num"),
            ("launch", "Launch Time (IST)", "")]
# Columns shown in the grid by default; the rest are available from the column picker icon.
EC2_DEFAULT_COLS = ("name", "id", "itype", "os", "vpc", "subnet", "sg", "ip", "state", "ebs", "launch")
_EC2_ALIASES = {
    "name": ("NAME", "INSTANCENAME", "SERVER", "HOSTNAME"),
    "id": ("INSTANCEID", "ID"),
    "ami": ("AMIID", "AMI", "IMAGEID"),
    "itype": ("INSTANCETYPE", "TYPE"),
    "os": ("OSTYPE", "OS", "PLATFORM", "PLATFORMDETAILS", "OPERATINGSYSTEM"),
    "arch": ("ARCHITECTURE", "ARCH"),
    "vpc": ("VPCID", "VPC"),
    "subnet": ("SUBNETID", "SUBNET"),
    "sg": ("SECURITYGROUPIDS", "SECURITYGROUPS", "SECURITYGROUPID", "SECURITYGROUP"),
    "ip": ("PRIVATEIP", "PRIVATEIPADDRESS", "PRIVATEIPV4", "IP", "IPADDRESS"),
    "state": ("STATE", "INSTANCESTATE", "STATUS"),
    "az": ("AVAILABILITYZONE", "AZ", "ZONE"),
    "root": ("ROOTVOLUMEGB", "ROOTVOLUME", "ROOTVOLUMESIZE", "ROOTVOLUMESIZEGB"),
    "ebs": ("TOTALEBSGB", "TOTALEBS", "EBSGB", "TOTALEBSSIZE", "TOTALEBSSIZEGB"),
    "launch": ("LAUNCHTIMEIST", "LAUNCHTIME", "LAUNCHDATE", "LAUNCHEDON", "LAUNCHTIMEUTC"),
}


def _ec2_num(v: str):
    try:
        return float(str(v).replace(",", "").strip())
    except ValueError:
        return None


def _ec2_gb(v: str) -> str:
    n = _ec2_num(v)
    if n is None:
        return (v or "").strip()
    return str(int(n)) if n == int(n) else f"{n:.1f}"


def load_ec2(path: Path) -> list:
    """Read the EC2 inventory: NAME, INSTANCE_ID, AMI_ID, INSTANCE_TYPE, OS_TYPE, ARCHITECTURE, VPC_ID,
    SUBNET_ID, SECURITY_GROUP_IDS, PRIVATE_IP, STATE, AVAILABILITY_ZONE, ROOT_VOLUME_GB, TOTAL_EBS_GB,
    LAUNCH_TIME_IST. Comma, tab, semicolon or pipe separated; headers are matched loosely."""
    lines = [ln for ln in path.read_text(encoding="utf-8-sig").splitlines() if ln.strip()]
    if not lines:
        sys.exit(f"ERROR: {path} is empty")
    delim = max(",\t;|", key=lambda d: lines[0].count(d))
    if lines[0].count(delim) == 0:
        delim = None  # whitespace-aligned export
    def split(ln):
        return [f.strip() for f in next(csv.reader([ln], delimiter=delim))] if delim else ln.split()
    header = split(lines[0])
    keys = [_norm(h) for h in header]
    col = {}
    for k, names in _EC2_ALIASES.items():
        col[k] = next((keys.index(n) for n in names if n in keys), None)
    if col["id"] is None or col["state"] is None:
        sys.exit(f"ERROR: {path}: EC2 file needs INSTANCE_ID and STATE columns. Found: {', '.join(header)}")
    def cell(t, k):
        i = col[k]
        return t[i].strip() if i is not None and i < len(t) else ""
    out, seen = [], set()
    for ln in lines[1:]:
        t = split(ln)
        iid = cell(t, "id")
        if not iid or iid in seen:
            continue
        seen.add(iid)
        disp, day = ec2_parse_time(cell(t, "launch"))
        e = {k: cell(t, k) for k in col}
        e.update({"state": (e["state"] or "unknown").lower(), "launch": disp, "day": day,
                  "os": e["os"] or "Unknown", "subnet": e["subnet"] or "Unknown",
                  "sg": re.sub(r"\s*[;|]\s*", ", ", e["sg"]),
                  "root_n": _ec2_num(e["root"]), "ebs_n": _ec2_num(e["ebs"]),
                  "root": _ec2_gb(e["root"]), "ebs": _ec2_gb(e["ebs"])})
        out.append(e)
    if not out:
        sys.exit(f"ERROR: no EC2 instances found in {path}")
    return out


def ec2_sheet_html(ec2: list) -> tuple:
    """Return (nav_button_html, section_html) for '2.8 EC2 Instance Status'."""
    total = len(ec2)
    n_run = sum(1 for e in ec2 if e["state"] == "running")
    n_stop = sum(1 for e in ec2 if e["state"] == "stopped")
    n_other = total - n_run - n_stop
    pct = lambda n: f"{(n / total * 100) if total else 0:.1f}"
    bucket = lambda e: e["state"] if e["state"] in ("running", "stopped") else "other"
    plural = lambda n, w: f"{n} {w}{'' if n == 1 else 's'}"

    # ---- date-wise launch chart (stacked: running / stopped / other) ----
    days = {}
    for e in ec2:
        d = days.setdefault(e["day"], {"running": 0, "stopped": 0, "other": 0})
        d[bucket(e)] += 1
    dated = sorted(k for k in days if k != "none")
    order = dated + (["none"] if "none" in days else [])
    totals = {k: sum(days[k].values()) for k in order}
    max_day = max(totals.values(), default=1)
    cw = max(680, 58 * len(order) + 70)
    ch, top, bottom = 270, 24, 202
    plot_h = bottom - top
    svg = [f'<svg viewBox="0 0 {cw} {ch}" style="min-width:{cw}px" role="img" aria-label="EC2 instances by launch date">']
    for v in sorted(set(round(max_day * i / 4) for i in range(5))):
        y = bottom - plot_h * v / max_day
        svg.append(f'<line x1="48" y1="{y:.1f}" x2="{cw-18}" y2="{y:.1f}" stroke="#e5ebf5"/>')
        svg.append(f'<text x="39" y="{y+4:.1f}" text-anchor="end" font-size="10" fill="#7182a5">{v}</text>')
    slot = (cw - 82) / max(1, len(order))
    bw = min(34, slot * .62)
    for i, k in enumerate(order):
        x = 55 + i * slot + (slot - bw) / 2
        y_cursor = bottom
        tip = (f'{"No launch date" if k == "none" else k}: {totals[k]} instance(s) - '
               f'{days[k]["running"]} running, {days[k]["stopped"]} stopped'
               + (f', {days[k]["other"]} other' if days[k]["other"] else ""))
        for st in ("running", "stopped", "other"):
            n = days[k][st]
            if not n:
                continue
            h = n / max_day * (plot_h - 4)
            y_cursor -= h
            svg.append(f'<rect data-ec2-date="{esc(k)}" style="cursor:pointer" x="{x:.1f}" y="{y_cursor:.1f}" '
                       f'width="{bw:.1f}" height="{h:.1f}" fill="{EC2_STATE_COLOR[st]}"><title>{esc(tip)}</title></rect>')
        svg.append(f'<text x="{x+bw/2:.1f}" y="{max(top-5, y_cursor-6):.1f}" text-anchor="middle" font-size="10" '
                   f'font-weight="700" fill="#142b5e">{totals[k]}</text>')
        label = "No date" if k == "none" else k[5:]
        svg.append(f'<text data-ec2-date="{esc(k)}" style="cursor:pointer" x="{x+bw/2:.1f}" y="{bottom+19}" '
                   f'text-anchor="middle" font-size="10" fill="#526486">{esc(label)}</text>')
    svg.append('</svg>')
    day_legend = ('<div class="ec2-legend">'
                  f'<span><i style="background:{EC2_STATE_COLOR["running"]}"></i>Running</span>'
                  f'<span><i style="background:{EC2_STATE_COLOR["stopped"]}"></i>Stopped</span>'
                  + (f'<span><i style="background:{EC2_STATE_COLOR["other"]}"></i>Other</span>' if n_other else "")
                  + '</div>')

    # ---- state insight rows (click to filter the grid) ----
    state_counts = {}
    for e in ec2:
        state_counts[e["state"]] = state_counts.get(e["state"], 0) + 1
    st_order = sorted(state_counts, key=lambda s: (s not in ("running", "stopped"), s != "running", s))
    st_max = max(state_counts.values(), default=1)
    st_rows = "".join(
        f'<button class="rrow repl" data-ec2-state="{esc(s)}"><span>{esc(s.title())}</span>'
        f'<span class="trk"><i style="width:{state_counts[s]/st_max*100:.1f}%;'
        f'background:{EC2_STATE_COLOR.get(s, EC2_STATE_COLOR["other"])}"></i></span>'
        f'<b>{state_counts[s]} <em>{pct(state_counts[s])}%</em></b></button>' for s in st_order)

    # ---- OS type and subnet-wise VM counts (bars split by running / stopped / other) ----
    def group(keyfn):
        g = {}
        for e in ec2:
            d = g.setdefault(keyfn(e), {"running": 0, "stopped": 0, "other": 0, "total": 0, "az": set()})
            d[bucket(e)] += 1
            d["total"] += 1
            if e["az"]:
                d["az"].add(e["az"])
        return g

    def bars(attr, groups, mono=False):
        mx = max((g["total"] for g in groups.values()), default=1)
        rows = []
        for k, g in sorted(groups.items(), key=lambda kv: (-kv[1]["total"], kv[0])):
            segs = "".join(f'<i style="width:{g[st]/mx*100:.1f}%;background:{EC2_STATE_COLOR[st]}"></i>'
                           for st in ("running", "stopped", "other") if g[st])
            sub = f'<small>{esc(", ".join(sorted(g["az"])))}</small>' if (attr == "subnet" and g["az"]) else ""
            tip = f'{k}: {g["total"]} VM(s) - {g["running"]} running, {g["stopped"]} stopped' + \
                  (f', {g["other"]} other' if g["other"] else "")
            rows.append(f'<button class="ec2-row" data-ec2-{attr}="{esc(k)}" title="{esc(tip)}">'
                        f'<span class="lb{" mono" if mono else ""}">{esc(k)}{sub}</span>'
                        f'<span class="ec2-trk">{segs}</span>'
                        f'<b>{g["total"]} <em>{pct(g["total"])}%</em></b></button>')
        return "".join(rows)
    os_groups, sub_groups = group(lambda e: e["os"]), group(lambda e: e["subnet"])
    os_rows, sub_rows = bars("os", os_groups), bars("subnet", sub_groups, mono=True)

    # ---- size-wise VM counts (total EBS per VM) ----
    size_g = {}
    for e in ec2:
        b = ec2_size_band(e["ebs_n"])
        e["band"] = b[1]
        g = size_g.setdefault(b[1], {"n": 0, "gb": 0.0})
        g["n"] += 1
        g["gb"] += e["ebs_n"] or 0
    shown = [b for b in EC2_SIZE_BANDS if b[3] and (b[1] != "Above 5 TB" or b[1] in size_g)]
    if EC2_NO_SIZE[1] in size_g:
        shown.append(EC2_NO_SIZE)
    s_max = max([size_g[b[1]]["n"] for b in shown if b[1] in size_g] + [1])
    gb_total = sum(g["gb"] for g in size_g.values()) or 1
    size_rows, size_tbl = [], []
    for cls, label, _, col in shown:
        g = size_g.get(label, {"n": 0, "gb": 0.0})
        size_rows.append(
            f'<button class="ec2-row" data-ec2-size="{esc(label)}" title="{esc(label)}: {g["n"]} VM(s)">'
            f'<span class="lb"><i class="dot" style="background:{col}"></i>{esc(label)}</span>'
            f'<span class="ec2-trk"><i style="width:{g["n"]/s_max*100:.1f}%;background:{col}"></i></span>'
            f'<b>{g["n"]} <em>{pct(g["n"])}%</em></b></button>')
        gb_txt = f'{g["gb"]:,.0f} GB' + (f' ({g["gb"]/1000:.2f} TB)' if g["gb"] >= 1000 else "")
        size_tbl.append(f'<tr data-ec2-size="{esc(label)}"><td><i class="dot" style="background:{col}"></i>{esc(label)}</td>'
                        f'<td class="r">{g["n"]}</td><td class="r">{gb_txt}</td>'
                        f'<td class="r">{g["gb"]/gb_total*100:.1f}%</td></tr>')
    size_rows, size_tbl = "".join(size_rows), "".join(size_tbl)
    tot_gb = sum(g["gb"] for g in size_g.values())
    size_tbl += (f'<tr class="tot"><td>Total</td><td class="r">{total}</td>'
                 f'<td class="r">{tot_gb:,.0f} GB' + (f' ({tot_gb/1000:.2f} TB)' if tot_gb >= 1000 else "") + '</td>'
                 f'<td class="r">100%</td></tr>')

    # ---- written insights ----
    ins = [("info", f"{total} EC2 instances in the inventory: {n_run} running ({pct(n_run)}%) and {n_stop} stopped ({pct(n_stop)}%).")]
    if n_other:
        others = ", ".join(f"{s} ({n})" for s, n in sorted(state_counts.items()) if s not in ("running", "stopped"))
        ins.append(("warn", f"{n_other} instance{'s are' if n_other != 1 else ' is'} in another state: {others}."))
    if dated:
        peak = max(totals[k] for k in dated)
        peaks = ", ".join(k for k in dated if totals[k] == peak)
        ins.append(("info", f"Busiest launch date: {peaks} ({plural(peak, 'instance')})."))
        ins.append(("info", f"Launches span {dated[0]} to {dated[-1]} across {plural(len(dated), 'day')} (IST)."))
        recent = [e for e in ec2 if e["day"] == dated[-1]]
        ins.append(("info", f"Latest launch date {dated[-1]}: {plural(len(recent), 'instance')}, "
                            f"{sum(1 for e in recent if e['state'] == 'running')} running."))
    os_mix = ", ".join(f"{k} ({g['total']})" for k, g in sorted(os_groups.items(), key=lambda kv: (-kv[1]["total"], kv[0])))
    ins.append(("info", f"OS mix: {os_mix}."))
    azs = {e["az"] for e in ec2 if e["az"]}
    top_sub = max(sub_groups.items(), key=lambda kv: (kv[1]["total"], kv[0]))
    ins.append(("info", f"Instances are spread across {plural(len(sub_groups), 'subnet')}"
                        + (f" in {plural(len(azs), 'availability zone')}" if azs else "")
                        + f". Largest subnet: {top_sub[0]} ({plural(top_sub[1]['total'], 'VM')})."))
    types = {}
    for e in ec2:
        if e["itype"]:
            types[e["itype"]] = types.get(e["itype"], 0) + 1
    if types:
        tt = max(types.items(), key=lambda kv: (kv[1], kv[0]))
        ins.append(("info", f"Most used instance type: {tt[0]} ({plural(tt[1], 'instance')}); {plural(len(types), 'type')} in total."))
    ebs_sum = sum(e["ebs_n"] or 0 for e in ec2)
    root_sum = sum(e["root_n"] or 0 for e in ec2)
    if ebs_sum or root_sum:
        ins.append(("info", f"Total EBS storage: {ebs_sum:,.0f} GB (root volumes {root_sum:,.0f} GB)."))
        big = max(((l, g["n"]) for l, g in size_g.items()), key=lambda x: (x[1], x[0]))
        ins.append(("info", f"Most VMs fall in the {big[0]} volume band ({plural(big[1], 'VM')})."))
        large = sum(g["n"] for l, g in size_g.items() if l in ("801 GB-1 TB", "1-5 TB", "Above 5 TB"))
        if large:
            ins.append(("warn", f"{plural(large, 'VM')} above 800 GB total storage: plan longer replication and cutover windows."))
    if n_stop:
        ins.append(("warn", f"{plural(n_stop, 'stopped instance')}: confirm they are intentional "
                            "(for example awaiting cutover) or release them to save cost."))
    else:
        ins.append(("ok", "No stopped instances."))
    if "none" in days:
        ins.append(("warn", f"{totals['none']} instance{'s have' if totals['none'] != 1 else ' has'} no readable launch time."))
    ips = {}
    for e in ec2:
        if e["ip"]:
            ips.setdefault(e["ip"], []).append(e["id"])
    dup = {ip: ids for ip, ids in ips.items() if len(ids) > 1}
    if dup:
        ins.append(("bad", "Duplicate private IPs: " + ", ".join(f"{ip} ({len(ids)})" for ip, ids in dup.items()) + "."))
    unnamed = sum(1 for e in ec2 if not e["name"])
    if unnamed:
        ins.append(("warn", f"{unnamed} instance{'s have' if unnamed != 1 else ' has'} no Name tag."))
    sym = {"ok": "&#10003;", "warn": "!", "bad": "!", "info": "&ndash;"}
    ins_html = "".join(f'<li><span class="tick {k}">{sym[k]}</span><span>{esc(t)}</span></li>' for k, t in ins)

    # ---- grid: every column ----
    def td(e, key, cls):
        v = e[key]
        if key == "state":
            return f'<td><span class="st {EC2_STATE_CLASS.get(e["state"], "st-sync")}">{esc(v.title())}</span></td>'
        if key in ("root", "ebs"):
            if not v:
                return '<td class="num">&mdash;</td>'
            return f'<td class="num"><span class="sz {ec2_size_band(e[key + "_n"])[0]}">{esc(v)}</span></td>'
        if key == "name":
            return f'<td class="host">{esc(v) if v else "<span class=muted>&mdash;</span>"}</td>'
        return f'<td{f" class={chr(34)}{cls}{chr(34)}" if cls else ""}>{esc(v) if v else "&mdash;"}</td>'
    rows = "".join(
        f'<tr data-state="{esc(e["state"])}" data-date="{esc(e["day"])}" data-os="{esc(e["os"])}" '
        f'data-subnet="{esc(e["subnet"])}" data-size="{esc(e["band"])}">' + "".join(td(e, k, c) for k, _, c in EC2_COLS) + '</tr>'
        for e in ec2)
    head = "".join(f"<th>{h}</th>" for _, h, _ in EC2_COLS)
    n_def = len(EC2_DEFAULT_COLS)
    col_opts = "".join(
        f'<label><input type="checkbox" data-ec2-col="{i}" data-def="{1 if k in EC2_DEFAULT_COLS else 0}"'
        f'{" checked" if k in EC2_DEFAULT_COLS else ""}><span>{h}</span></label>'
        for i, (k, h, _) in enumerate(EC2_COLS))
    col_picker = (
        '<div class="ec2-colwrap"><button type="button" class="ec2-colbtn" id="ec2-colbtn" aria-expanded="false" '
        'title="Choose columns to display">'
        '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" '
        'stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="2"/>'
        '<line x1="9" y1="4" x2="9" y2="20"/><line x1="15" y1="4" x2="15" y2="20"/></svg>'
        f'<span id="ec2-colcount">{n_def}/{len(EC2_COLS)}</span></button>'
        '<div class="ec2-colpanel" id="ec2-colpanel" hidden>'
        '<div class="ph"><span>Show columns</span><span id="ec2-colcount2" class="muted"></span></div>'
        '<div class="pa"><button type="button" id="ec2-col-all">Select all</button>'
        '<button type="button" id="ec2-col-def">Default</button></div>'
        f'{col_opts}</div></div>')

    seg = (f'<button data-ec2-state="all" aria-pressed="true">All <em>{total}</em></button>'
           f'<button data-ec2-state="running" aria-pressed="false">Running <em>{n_run}</em></button>'
           f'<button data-ec2-state="stopped" aria-pressed="false">Stopped <em>{n_stop}</em></button>')

    nav = ('<button class="nav-item" data-sheet="ec2"><span class="nav-icon">&#9729;</span>'
           f'<span class="nav-lbl">2.8 EC2 Instance Status</span><span class="nav-count">{total}</span></button>')
    sheet = f'''<section class="sheet" id="ec2"><div class="wrap">
<div class="shdr"><div><div class="shdr-title">2.8 EC2 Instance Status</div>
<div class="shdr-sub">Target EC2 instances from the EC2 inventory export: state, launch timeline, OS type, subnet placement and storage. Launch times are in IST.</div></div>
<span class="shdr-pill">{total} instances</span></div>

<div class="kpis">
<button class="kpi ec2-kpi" data-ec2-state="all" style="--kc:#2563eb"><div class="lbl">Total EC2 Instances</div><div class="v">{total}</div><div class="h">In the inventory</div></button>
<button class="kpi ec2-kpi run" data-ec2-state="running"><div class="lbl">Running</div><div class="v">{n_run}</div><div class="h">{pct(n_run)}% of instances</div></button>
<button class="kpi ec2-kpi stop" data-ec2-state="stopped"><div class="lbl">Stopped</div><div class="v">{n_stop}</div><div class="h">{pct(n_stop)}% of instances</div></button>
</div>

<div class="chart-grid two">
<div class="card"><div class="card-h">Date-wise launch status</div>{day_legend}
<div class="arch-chart-scroll">{"".join(svg)}</div>
<div class="chart-foot">Instances launched per day, split by current state. Click a column to filter the grid below.</div></div>
<div class="card"><div class="card-h">Instance state</div>
<div class="rlist">{st_rows}</div>
<div class="chart-foot">Count and share of all instances. Click a state to filter the grid below.</div></div>
</div>

<div class="chart-grid two">
<div class="card"><div class="card-h">OS type</div>{day_legend}
<div class="ec2-list">{os_rows}</div>
<div class="chart-foot">VM count per operating system, split by state. Click a row to filter the grid; click again to clear.</div></div>
<div class="card"><div class="card-h">Subnet-wise VM count</div>{day_legend}
<div class="ec2-list">{sub_rows}</div>
<div class="chart-foot">VM count per subnet (availability zone shown under each subnet). Click a row to filter the grid; click again to clear.</div></div>
</div>

<div class="chart-grid two">
<div class="card"><div class="card-h">Size-wise VM count</div>
<div class="ec2-list">{size_rows}</div>
<div class="chart-foot">VMs per total EBS volume size band (1 TB = 1000 GB). Click a row to filter the grid; click again to clear.</div></div>
<div class="card"><div class="card-h">Storage by size band</div>
<table class="ec2-mini"><thead><tr><th>Size band</th><th class="r">VMs</th><th class="r">Total storage</th><th class="r">Share</th></tr></thead>
<tbody>{size_tbl}</tbody></table>
<div class="chart-foot">The same colours highlight the Root Volume and Total EBS columns in the grid.</div></div>
</div>

<div class="card"><div class="card-h">EC2 insights</div><ul class="findings">{ins_html}</ul></div>

<div class="fbar"><div class="seg" id="ec2-seg">{seg}</div>
<input class="srch" id="ec2-srch" type="search" placeholder="Search name, IP, subnet, OS ...">
<button class="act-btn" id="ec2-export">&#128229; Export to Excel</button></div>
<div class="active-filter" id="ec2-af" hidden><span></span><button id="ec2-af-clear">Clear filter</button></div>

<div class="tbl-wrap"><div class="tbl-top"><span>EC2 Instances <span id="ec2-count" class="muted"></span></span>{col_picker}</div>
<div class="tbl-scroll"><table class="dt" id="tbl-ec2"><thead><tr>{head}</tr></thead>
<tbody>{rows}</tbody></table></div></div>
</div></section>
'''
    return nav, sheet


EC2_CSS = """
.ec2-kpi::before{background:var(--kc,linear-gradient(90deg,#06b6d4,#2563eb))}
.ec2-kpi.run{--kc:#16a34a}.ec2-kpi.run::before{background:#16a34a}
.ec2-kpi.stop{--kc:#8190b0}.ec2-kpi.stop::before{background:#8190b0}
.ec2-legend{display:flex;gap:16px;font-size:11.5px;color:var(--muted);margin:0 0 8px}
.ec2-legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px}
#ec2 .chart-grid.two{align-items:start}
#ec2 .active-filter[hidden]{display:none}
#ec2 rect.sel{stroke:#142b5e;stroke-width:2}
.ec2-list{display:flex;flex-direction:column;gap:6px;max-height:340px;overflow:auto;padding-right:4px}
.ec2-row{display:grid;grid-template-columns:minmax(110px,215px) 1fr 78px;align-items:center;gap:12px;padding:8px 12px;
  border:1px solid #dfe6f3;border-radius:10px;background:#f7f9fd;cursor:pointer;font:inherit;color:inherit;text-align:left}
.ec2-row:hover{border-color:#2563eb}
.ec2-row.sel{background:#e8f0ff;border-color:#2563eb}
.ec2-row .lb{font-size:12.5px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.ec2-row .lb.mono{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:11.5px}
.ec2-row .lb small{display:block;font-family:inherit;font-weight:400;font-size:10.5px;color:var(--muted)}
.ec2-row b{text-align:right;font-size:13px}
.ec2-row b em{font-style:normal;font-weight:500;color:var(--muted);font-size:11px}
.ec2-trk{display:flex;height:10px;background:#e5ebf5;border-radius:6px;overflow:hidden}
.ec2-trk i{display:block;height:100%}
#tbl-ec2 th,#tbl-ec2 td{white-space:nowrap}
#tbl-ec2 td.sg{white-space:normal;min-width:210px;max-width:280px;word-break:break-word}
#tbl-ec2 td.num{text-align:right}
#ec2 .tbl-wrap{overflow:visible}
#ec2 .tbl-top{display:flex;align-items:center;justify-content:space-between;position:relative;border-radius:12px 12px 0 0}
#ec2 .tbl-scroll{border-radius:0 0 12px 12px}
.ec2-colwrap{position:relative}
.ec2-colbtn{display:flex;align-items:center;gap:7px;border:1px solid #cfd9ee;background:#fff;color:#1d3a8a;border-radius:8px;
  padding:5px 10px;cursor:pointer;font:inherit;font-size:11px;font-weight:700;letter-spacing:0}
.ec2-colbtn:hover,.ec2-colbtn[aria-expanded="true"]{background:#e8f0ff;border-color:#2563eb}
.ec2-colpanel{position:absolute;right:0;top:calc(100% + 8px);width:270px;max-height:min(540px,75vh);overflow:auto;background:#fff;
  border:1px solid #dfe6f3;border-radius:12px;box-shadow:0 14px 34px rgba(15,27,61,.2);padding:12px;z-index:40;
  font-weight:500;text-transform:none;letter-spacing:0}
.ec2-colpanel[hidden]{display:none}
.ec2-colpanel .ph{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;font-size:12px;font-weight:800;color:var(--navy)}
.ec2-colpanel .pa{display:flex;gap:6px;margin-bottom:8px}
.ec2-colpanel .pa button{flex:1;border:1px solid #cfd9ee;background:#f3f7ff;border-radius:7px;padding:6px;font:inherit;font-size:11px;font-weight:700;color:#1d3a8a;cursor:pointer}
.ec2-colpanel .pa button:hover{background:#e0eaff}
.ec2-colpanel label{display:flex;align-items:center;gap:9px;padding:6px;border-radius:7px;font-size:12.5px;cursor:pointer;color:var(--navy)}
.ec2-colpanel label:hover{background:#f3f7ff}
.ec2-colpanel input{accent-color:#2563eb;width:15px;height:15px}
.sz{display:inline-block;min-width:58px;text-align:center;padding:3px 11px;border-radius:999px;border:1px solid;font-weight:700;font-size:12px}
.dot{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:8px;vertical-align:-1px}
.ec2-mini{width:100%;border-collapse:collapse;font-size:12.5px}
.ec2-mini th{font-size:10.5px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);text-align:left;padding:6px 8px;border-bottom:1px solid #dfe6f3}
.ec2-mini td{padding:8px;border-bottom:1px solid #eef2f9;cursor:pointer}
.ec2-mini .r{text-align:right}
.ec2-mini tr.tot td{font-weight:700;border-bottom:0;cursor:default}
.ec2-mini tbody tr:not(.tot):hover td{background:#f3f7ff}
.ec2-mini tr.sel td{background:#e8f0ff}
.ec2-row .lb{display:flex;align-items:center}
.ec2-trk{height:12px}
.st.ec2-stopped{background:#fde8ea;color:#b4283a}
.st.ec2-stopped::before{background:#f0616d}
"""
EC2_CSS += ec2_size_css()

EC2_JS = """<script>
(function(){
  const sec=document.getElementById('ec2'); if(!sec) return;
  const rows=Array.from(sec.querySelectorAll('#tbl-ec2 tbody tr'));
  const srch=document.getElementById('ec2-srch');
  const af=document.getElementById('ec2-af');
  const f={state:'all',date:'all',os:'all',subnet:'all',size:'all'};
  const LBL={date:'Launch date',os:'OS',subnet:'Subnet',size:'Volume size'};
  function apply(){
    const q=(srch.value||'').trim().toLowerCase();
    let n=0;
    rows.forEach(tr=>{
      const d=tr.dataset;
      const ok=(f.state==='all'||d.state===f.state)&&(f.date==='all'||d.date===f.date)&&
               (f.os==='all'||d.os===f.os)&&(f.subnet==='all'||d.subnet===f.subnet)&&(f.size==='all'||d.size===f.size)&&
               (!q||tr.textContent.toLowerCase().includes(q));
      tr.hidden=!ok; if(ok) n++;
    });
    sec.querySelectorAll('#ec2-seg button').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.ec2State===f.state)));
    sec.querySelectorAll('[data-ec2-date]').forEach(el=>el.classList.toggle('sel',f.date!=='all'&&el.dataset.ec2Date===f.date));
    sec.querySelectorAll('[data-ec2-os]').forEach(el=>el.classList.toggle('sel',f.os!=='all'&&el.dataset.ec2Os===f.os));
    sec.querySelectorAll('[data-ec2-subnet]').forEach(el=>el.classList.toggle('sel',f.subnet!=='all'&&el.dataset.ec2Subnet===f.subnet));
    sec.querySelectorAll('[data-ec2-size]').forEach(el=>el.classList.toggle('sel',f.size!=='all'&&el.dataset.ec2Size===f.size));
    document.getElementById('ec2-count').textContent='- showing '+n+' of '+rows.length;
    const act=['date','os','subnet','size'].filter(k=>f[k]!=='all');
    af.hidden=!act.length;
    af.querySelector('span').textContent=act.map(k=>LBL[k]+': '+(f[k]==='none'?'No launch date':f[k])).join('   |   ');
  }
  function toggle(k,v){ f[k]=(f[k]===v)?'all':v; apply(); }
  const boxes=Array.from(sec.querySelectorAll('input[data-ec2-col]'));
  const panel=document.getElementById('ec2-colpanel'), cbtn=document.getElementById('ec2-colbtn');
  const cstyle=document.createElement('style'); document.head.appendChild(cstyle);
  function applyCols(){
    let css='', on=0;
    boxes.forEach((b,i)=>{ if(b.checked) on++; else css+='#tbl-ec2 th:nth-child('+(i+1)+'),#tbl-ec2 td:nth-child('+(i+1)+'){display:none}'; });
    cstyle.textContent=css;
    const txt=on+'/'+boxes.length;
    document.getElementById('ec2-colcount').textContent=txt;
    document.getElementById('ec2-colcount2').textContent=on+' of '+boxes.length+' shown';
  }
  function setPanel(open){ panel.hidden=!open; cbtn.setAttribute('aria-expanded',String(open)); }
  cbtn.addEventListener('click',e=>{ e.stopPropagation(); setPanel(panel.hidden); });
  panel.addEventListener('click',e=>e.stopPropagation());
  document.addEventListener('click',()=>setPanel(false));
  document.addEventListener('keydown',e=>{ if(e.key==='Escape') setPanel(false); });
  boxes.forEach(b=>b.addEventListener('change',()=>{
    if(!boxes.some(x=>x.checked)) b.checked=true;   // keep at least one column
    applyCols();
  }));
  document.getElementById('ec2-col-all').addEventListener('click',()=>{ boxes.forEach(b=>b.checked=true); applyCols(); });
  document.getElementById('ec2-col-def').addEventListener('click',()=>{ boxes.forEach(b=>b.checked=b.dataset.def==='1'); applyCols(); });
  function exportCsv(){
    const t=document.getElementById('tbl-ec2');
    const keep=boxes.map(b=>b.checked);   // export exactly the columns currently shown
    const out=[Array.from(t.querySelectorAll('thead th')).filter((_,i)=>keep[i]).map(th=>th.textContent.trim())];
    t.querySelectorAll('tbody tr').forEach(tr=>{ if(!tr.hidden) out.push(Array.from(tr.cells).filter((_,i)=>keep[i]).map(td=>td.textContent.trim())); });
    const csv=out.map(r=>r.map(c=>'"'+String(c).replace(/"/g,'""')+'"').join(',')).join(String.fromCharCode(13,10));
    const a=document.createElement('a');
    a.href=URL.createObjectURL(new Blob([String.fromCharCode(65279)+csv],{type:'text/csv;charset=utf-8'}));
    a.download='ec2_instances_export.csv'; document.body.appendChild(a); a.click(); a.remove();
  }
  sec.addEventListener('click',e=>{
    let el;
    if(el=e.target.closest('[data-ec2-state]')){f.state=el.dataset.ec2State; apply(); return;}
    if(el=e.target.closest('[data-ec2-date]')){toggle('date',el.dataset.ec2Date); return;}
    if(el=e.target.closest('[data-ec2-os]')){toggle('os',el.dataset.ec2Os); return;}
    if(el=e.target.closest('[data-ec2-subnet]')){toggle('subnet',el.dataset.ec2Subnet); return;}
    if(el=e.target.closest('[data-ec2-size]')){toggle('size',el.dataset.ec2Size); return;}
    if(e.target.closest('#ec2-af-clear')){f.date=f.os=f.subnet=f.size='all'; apply(); return;}
    if(e.target.closest('#ec2-export')) exportCsv();
  });
  srch.addEventListener('input',apply);
  applyCols();
  apply();
})();
</script>
"""


def mgn_build(cur: dict, prev: dict, left_logo: str, right_logo: str,
          title: str, subtitle: str, as_of: str, generated: str, ec2: Optional[list] = None) -> str:
    ec2_nav, ec2_sheet = ec2_sheet_html(ec2) if ec2 else ("", "")
    total = len(cur)
    archived_servers = [s for s in cur.values() if getattr(s, "archived", False)]
    active_servers = [s for s in cur.values() if not getattr(s, "archived", False)]
    archived_count = len(archived_servers)
    active_count = len(active_servers)
    # Keep full inventory counts for the master inventory, but use active-only
    # counts in operational sections. Archived means MGN migration completed.
    counts = {c: sum(1 for s in cur.values() if s.cat == c) for c in CAT_ORDER}
    active_counts = {c: sum(1 for s in active_servers if s.cat == c) for c in CAT_ORDER}
    active_run_n = active_counts["ready"] + active_counts["sync"]
    active_fail_n = active_counts["stall"] + active_counts["stop"]
    avg = round(sum(s.sync for s in cur.values()) / total)
    widths = {c: round(counts[c] / total * 100, 1) for c in CAT_ORDER}
    fail_n = counts["stall"] + counts["stop"]
    run_n = counts["ready"] + counts["sync"]

    stalled = [s for s in active_servers if s.cat == "stall"]
    stopped = [s for s in active_servers if s.cat == "stop"]

    # Comparison with the previous export (optional)
    new = [n for n in cur if n not in prev]
    changed = [(prev[n], cur[n]) for n in cur if n in prev and prev[n].cat != cur[n].cat]
    stuck = [cur[n] for n in cur if n in prev
             and prev[n].cat == cur[n].cat and cur[n].cat in ("sync", "stall")
             and cur[n].sync == prev[n].sync]
    regress = [cur[n] for n in cur if n in prev and cur[n].sync < prev[n].sync]

    # Summary findings
    findings = [("ok", f"{counts['ready']} servers are at 100% in continuous replication "
                       f"(READY_FOR_TEST)."),]
    findings.append(("info", f"Average sync across all {total} servers is {avg}%."))
    if stalled:
        findings.append(("bad", f"{len(stalled)} servers are stalled: "
                         + ", ".join(f"{s.name} ({s.sync}%)" for s in stalled) + "."))
    if stuck:
        findings.append(("warn", "No progress since the previous export for "
                         + ", ".join(f"{s.name} ({s.sync}%)" for s in stuck)
                         + ". These are likely stuck, not slow."))
    if stopped:
        findings.append(("info", f"{len(stopped)} servers are STOPPED at 0% and have not started "
                                 f"replication."))
    if not prev:
        findings.append(("info", "No previous export was given, so progress changes are not shown."))

    tick_cls = {"ok": "ok", "warn": "warn", "bad": "bad", "info": "info"}
    tick_sym = {"ok": "&#10003;", "warn": "!", "bad": "!", "info": "&ndash;"}
    findings_html = "\n".join(
        f'<li><span class="tick {tick_cls[k]}">{tick_sym[k]}</span><span>{esc(t)}</span></li>'
        for k, t in findings)

    # Changes card
    change_items = []
    if prev:
        if new:
            change_items.append(("warn", f"{len(new)} new servers: " + ", ".join(new) + "."))
        gone = [n for n in prev if n not in cur]
        if gone:
            change_items.append(("warn", f"{len(gone)} servers no longer in the export: " + ", ".join(gone) + "."))
        for p, c in changed:
            change_items.append(("info", f"{c.name}: {CAT_LABEL[p.cat]} to {CAT_LABEL[c.cat]} "
                                         f"({c.sync}%)."))
        if regress:
            change_items.append(("bad", "Sync went down for "
                                 + ", ".join(f"{s.name}" for s in regress) + "."))
        else:
            change_items.append(("ok", "No server's sync % went down since the previous export."))
    changes_html = "\n".join(
        f'<li><span class="tick {tick_cls[k]}">{tick_sym[k]}</span><span>{esc(t)}</span></li>'
        for k, t in change_items) or '<li><span class="tick info">&ndash;</span><span>No previous export provided.</span></li>'

    # Attention tables
    def attention_table(items, empty_msg):
        if not items:
            return f'<div class="tbl-wrap"><div class="tbl-top">{empty_msg}</div></div>'
        return ('<table class="dt"><thead><tr><th>Server</th><th>OS</th><th>Source IP</th>'
                '<th>Replication Start (UTC)</th><th class="C">Sync %</th><th>Replication Status</th>'
                '<th>Lifecycle Status</th><th>Status</th></tr></thead><tbody>'
                + "".join(row_attention(s) for s in items) + '</tbody></table>')

    rows_all = "\n".join(row_all(s) for s in cur.values())
    stall_table = attention_table(stalled, "No stalled servers")
    stop_table = attention_table(stopped, "No stopped servers")

    kpi = lambda color, sheet, filt, label, value, hint: (
        f'<button class="kpi" style="--kc:{color}" data-sheet="{sheet}"'
        + (f' data-filter="{filt}"' if filt else '')
        + f'><div class="lbl">{label}</div><div class="v">{value}</div><div class="h">{hint}</div></button>')

    
    summary_kpis = "\n".join([
        kpi(
        "#4812A2",
        "all",
        "",
        "Total Servers",
        total,
        "MGN Inventory"
        ),

        kpi(
        "#16A34A",
        "all",
        "",
        "Active Servers",
        active_count,
        "Migration Scope"
        ),

        kpi(
        "#6B7280",
        "archived",
        "",
        "Archived Servers",
        archived_count,
        "Archived Inventory"
        )

    ])


    stack = "".join(
        f'<span style="width:{widths[c]}%;background:{CAT_COLOR[c]}"></span>' for c in CAT_ORDER)
    legend = "".join(
        f'<span><i style="background:{CAT_COLOR[c]}"></i>{CAT_LABEL[c]} {counts[c]}</span>'
        for c in CAT_ORDER)

    filter_btns = "\n          ".join([
        f'<button data-filter="all" aria-pressed="true">All <em>{total}</em></button>',
        f'<button data-filter="ready" aria-pressed="false">Ready <em>{counts["ready"]}</em></button>',
        f'<button data-filter="run" aria-pressed="false">Running <em>{run_n}</em></button>',
        f'<button data-filter="sync" aria-pressed="false">Syncing <em>{counts["sync"]}</em></button>',
        f'<button data-filter="stall" aria-pressed="false">Stalled <em>{counts["stall"]}</em></button>',
        f'<button data-filter="stop" aria-pressed="false">Stopped <em>{counts["stop"]}</em></button>',
        f'<button data-filter="fail" aria-pressed="false">Failed <em>{fail_n}</em></button>',
    ])

    # ---- Summary charts (clickable: each opens All Servers with the matching filter)
    fail_n = counts["stall"] + counts["stop"]
    run_n = counts["ready"] + counts["sync"]

    def donut(segs, center_text, center_label):
        C = 2 * math.pi * 45
        parts, off = [], 0.0
        for frac, color in segs:
            L = max(0.0, min(frac, 1.0)) * C
            if L <= 0:
                continue
            parts.append(f'<circle cx="60" cy="60" r="45" fill="none" stroke="{color}" stroke-width="14" '
                         f'stroke-dasharray="{L:.2f} {C - L:.2f}" stroke-dashoffset="{-off:.2f}"/>')
            off += L
        return ('<svg viewBox="0 0 120 120" width="150" height="150" role="img">'
                '<g transform="rotate(-90 60 60)"><circle cx="60" cy="60" r="45" fill="none" '
                'stroke="#EDEFF7" stroke-width="14"/>' + "".join(parts) + '</g>'
                f'<text x="60" y="58" text-anchor="middle" font-size="20" font-weight="800" fill="#00214D">{center_text}</text>'
                f'<text x="60" y="74" text-anchor="middle" font-size="8" fill="#5C5B76">{center_label}</text></svg>')

    pct = lambda n: round(n / total * 100)
    success_card = (
        '<button class="card chart" data-sheet="all" data-filter="ready">'
        '<div class="card-h">Success ratio</div><div class="chart-body">'
        + donut([(counts["ready"] / total, "#2E8B72")], f'{pct(counts["ready"])}%', "successful")
        + '<ul class="chart-legend">'
        f'<li><i style="background:#2E8B72"></i>Successful <b>{counts["ready"]}</b></li>'
        f'<li><i style="background:#D9DCE8"></i>Not yet ready <b>{total - counts["ready"]}</b></li>'
        '</ul></div><div class="chart-foot">Click to view successful servers</div></button>')

    failure_card = (
        '<button class="card chart" data-sheet="all" data-filter="fail">'
        '<div class="card-h">Failure</div><div class="chart-body">'
        + donut([(fail_n / total, "#C0392B")], f'{pct(fail_n)}%', "failed")
        + '<ul class="chart-legend">'
        f'<li><i style="background:#C0392B"></i>Stalled <b>{counts["stall"]}</b></li>'
        f'<li><i style="background:#8E8DA8"></i>Stopped <b>{counts["stop"]}</b></li>'
        '</ul></div><div class="chart-foot">Click to view failed servers</div></button>')

    stalled_bars = "".join(
        f'<div class="hbar"><span class="hb-name">{esc(s.name)}</span>'
        f'<span class="hb-track"><i style="width:{s.sync}%"></i></span><b>{s.sync}%</b></div>'
        for s in stalled) or '<p class="muted">No stalled servers</p>'
    stalled_card = (
        '<button class="card chart" data-sheet="all" data-filter="stall">'
        '<div class="card-h">Stalled servers (sync %)</div>'
        f'<div class="hbars">{stalled_bars}</div>'
        f'<div class="chart-foot">{pct(counts["stall"])}% of servers stalled &middot; click to view</div></button>')

    running_card = (
        '<button class="card chart" data-sheet="all" data-filter="run">'
        '<div class="card-h">Running share</div><div class="chart-body">'
        + donut([(run_n / total, "#36A287")], f'{pct(run_n)}%', "running")
        + '<ul class="chart-legend">'
        f'<li><i style="background:#36A287"></i>Running <b>{run_n}</b></li>'
        f'<li><i style="background:#D9DCE8"></i>Not running <b>{total - run_n}</b></li>'
        '</ul></div><div class="chart-foot">Running = ready + syncing. Click to view</div></button>')

    charts_html = f'<div class="chart-grid">{success_card}{failure_card}{stalled_card}{running_card}</div>'

    # ---- Lifecycle and replication charts (summary). Clicks open All Servers with a filter.
    life_ready = sum(1 for s in cur.values() if s.life == "READY_FOR_TEST")
    life_not = total - life_ready
    lfr_not_ready = sum(1 for s in cur.values() if s.life == "READY_FOR_TEST" and s.cat != "ready")
    life_note = (f"Lifecycle is set by MGN. {lfr_not_ready} of the {life_ready} marked ready for test are not "
                 f"ready in status (still syncing or stalled). Click a tile to view those servers.")
    lifecycle_html = (
        '<div class="card life-card"><div class="card-h">Lifecycle status</div>'
        '<div class="life-tiles">'
        f'<button class="life-tile ok" data-sheet="all" data-filter="life:READY_FOR_TEST">'
        f'<span>Ready for test</span><b>{life_ready}</b><em>{pct(life_ready)}% of servers</em></button>'
        f'<button class="life-tile no" data-sheet="all" data-filter="life:NOT_READY">'
        f'<span>Not ready</span><b>{life_not}</b><em>{pct(life_not)}% of servers</em></button>'
        '</div>'
        '<div class="split"><i style="width:' + f'{life_ready / total * 100:.1f}' + '%;background:#2E8B72"></i>'
        '<i style="width:' + f'{life_not / total * 100:.1f}' + '%;background:#F36C24"></i></div>'
        f'<div class="chart-foot">{esc(life_note)}</div></div>')

    # Every replication state is always shown, even when it has no servers (shown empty).
    repl_states = ["CONTINUOUS", "BACKLOG", "INITIAL_SYNC", "CREATING_SNAPSHOT", "INITIATING", "STALLED", "STOPPED"]
    repl_states += sorted({s.repl for s in cur.values()} - set(repl_states))  # unknown states too
    repl_counts = {}
    for st in repl_states:
        grp = [s for s in cur.values() if s.repl == st]
        r_cnt = sum(1 for s in grp if s.life == "READY_FOR_TEST")
        repl_counts[st] = (r_cnt, len(grp) - r_cnt)
    max_cnt = max([r + n for r, n in repl_counts.values()] + [1])
    STATE_COLOR = {"CONTINUOUS": "#2E8B72", "BACKLOG": "#F5A524", "INITIAL_SYNC": "#0087C6",
                   "INITIATING": "#4812A2", "STALLED": "#C0392B", "STOPPED": "#8E8DA8", "CREATING_SNAPSHOT": "#64748B"}
    repl_rows = ""
    for st in repl_states:
        r_cnt, n_cnt = repl_counts[st]
        tot = r_cnt + n_cnt
        share = (tot / total * 100) if total else 0
        bar_w = (tot / max_cnt * 100) if max_cnt else 0
        repl_rows += (
            f'<button class="rrow repl" data-sheet="all" data-filter="repl:{st}">'
            f'<span>{esc(REPL_LABEL.get(st, st))}</span>'
            f'<span class="trk"><i style="width:{bar_w:.1f}%;background:{STATE_COLOR.get(st, "#8E8DA8")}"></i></span>'
            f'<b>{tot} <em>{share:.0f}%</em></b></button>')
    replication_html = (
        '<div class="card"><div class="card-h">Replication state</div>'
        f'<div class="rlist">{repl_rows}</div>'
        '<div class="chart-foot">Count and share of all servers. Click a state to view those servers.</div></div>')

    lifecycle_html = f'<div class="chart-grid two">{lifecycle_html}{replication_html}</div>'

    os_c = {"Windows": 0, "Linux": 0, "Other": 0}
    for _s in cur.values():
        os_c[os_family(_s.os)] += 1
    def _inv(label, value):
        return f'<div class="kpi"><div class="lbl">{esc(label)}</div><div class="v">{value}</div></div>'
    lt_yes = sum(1 for _s in cur.values() if launch_test_key(_s) == "yes")
    lc_prog = sum(1 for _s in cur.values() if launch_cut_key(_s) == "progress")
    lc_done = sum(1 for _s in cur.values() if launch_cut_key(_s) == "done")
    rfc_inv = sum(1 for _s in cur.values() if _s.life == "READY_FOR_CUTOVER")
    inv_kpis = "".join([
        _inv("Servers in export", total),
        _inv("Windows servers", os_c["Windows"]),
        _inv("Linux servers", os_c["Linux"]),
        _inv("Other OS", os_c["Other"]),
        _inv("Ready for test", counts["ready"]),
        _inv("Syncing", counts["sync"]),
        _inv("Stalled", counts["stall"]),
        _inv("Stopped", counts["stop"]),
        _inv("Test launch", lt_yes),
        _inv("Ready for cutover", rfc_inv),
        _inv("Cutover in progress", lc_prog),
        _inv("Cutover completed", lc_done),
    ])
    LIFE_ORDER = ["NOT_READY", "READY_FOR_TEST", "TESTING", "READY_FOR_CUTOVER", "CUTTING_OVER",
                  "CUTOVER", "CUTOVER_COMPLETED", "FINALIZED", "DISCONNECTED"]
    life_vals = LIFE_ORDER + sorted({_s.life for _s in cur.values() if _s.life} - set(LIFE_ORDER))
    life_counts = {v: sum(1 for _s in cur.values() if _s.life == v) for v in life_vals}
    life_max = max(life_counts.values(), default=1) or 1
    life_rows = "".join(
        f'<button class="rrow life" data-sheet="all" data-filter="life:{esc(v)}">'
        f'<span>{esc(v.replace("_", " ").title())}</span>'
        f'<span class="trk"><i style="width:{life_counts[v] / life_max * 100:.1f}%"></i></span>'
        f'<b>{life_counts[v]} <em>{(life_counts[v] / total * 100) if total else 0:.0f}%</em></b></button>'
        for v in life_vals)
    lifecycle_states_html = (
        '<div class="card"><div class="card-h">Lifecycle states</div>'
        f'<div class="rlist">{life_rows}</div>'
        '<div class="chart-foot">Lifecycle as reported by MGN. Click a state to view those servers.</div></div>')

    # Needs attention (same rules as the reference dashboard) and time-left estimates
    try:
        now_utc = datetime.strptime(generated.replace(" UTC", "").strip(), "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
    except ValueError:
        now_utc = datetime.now(timezone.utc)

    def _hm(hours: float) -> str:
        m = int(round(hours * 60))
        return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m}m"

    alerts = []
    for s in cur.values():
        if s.cat == "stall":
            detail = ("Lifecycle says ready for test, but replication is stalled. Do not cut over. "
                      if s.life == "READY_FOR_TEST" else "")
            alerts.append(("bad", "stall", f"{s.name} is stalled at {s.sync}%",
                           detail + "Check agent installation and registration, and whether a duplicate is already replicating."))
        elif s.cat == "stop":
            alerts.append(("warn", "stop", f"{s.name} has replication stopped at {s.sync}%",
                           "Restart replication, or confirm the server is no longer part of the migration."))
        elif s.cat == "sync":
            if s.life == "READY_FOR_TEST":
                alerts.append(("warn", "sync", f"{s.name} is marked ready but still syncing",
                               f"Replication state: {mgn_repl_label(s)} at {s.sync}%. Confirm it clears before testing."))
            elapsed = left = None
            if s.start != "N/A" and 0 < s.sync < 100:
                try:
                    started = datetime.strptime(s.start, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
                    elapsed = (now_utc - started).total_seconds() / 3600
                except ValueError:
                    elapsed = None
                if elapsed and elapsed > 0:
                    left = (100 - s.sync) / (s.sync / elapsed)
            if elapsed is not None and elapsed >= 2:
                eta = f"Time left: about {_hm(left)}." if left is not None else "Time left: not estimated."
                alerts.append(("warn", "sync", f"{s.name} has been running for {_hm(elapsed)}",
                               f"{s.sync}% complete. {eta}"))
    alerts.sort(key=lambda a: 0 if a[0] == "bad" else 1)
    if alerts:
        attn_items = "".join(
            f'<button class="alert {sev}" data-sheet="all" data-filter="{flt}">'
            f'<span class="dot"></span><div><b>{esc(title)}</b><span>{esc(detail)}</span></div></button>'
            for sev, flt, title, detail in alerts)
    else:
        attn_items = '<div class="allclear">No servers need attention.</div>'
    attn_card = (f'<div class="card"><div class="card-h">Needs attention ({len(alerts)})</div>'
                 f'<div class="alerts">{attn_items}</div></div>')

    os_groups = {}
    for s in cur.values():
        key = (s.os or "N/A").strip() or "N/A"
        os_groups[key] = os_groups.get(key, 0) + 1
    os_max = max(os_groups.values(), default=1)
    os_rows = "".join(
        f'<button class="rrow" data-sheet="all" data-filter="os:{esc(name)}">'
        f'<span>{esc(name)}</span><span class="trk"><i style="width:{n / os_max * 100:.1f}%"></i></span>'
        f'<b>{n}</b></button>'
        for name, n in sorted(os_groups.items(), key=lambda kv: -kv[1]))
    os_card = (f'<div class="card"><div class="card-h">Operating systems</div>'
               f'<div class="rlist">{os_rows}</div>'
               f'<div class="chart-foot">Click an operating system to see its servers.</div></div>')
    attention_row = f'<div class="grid2">{attn_card}{os_card}</div>'

    lt_counts = {"yes": 0, "no": 0}
    lc_counts = {"done": 0, "progress": 0, "none": 0}
    for _s in active_servers:
        lt_counts[launch_test_key(_s)] += 1
        lc_counts[launch_cut_key(_s)] += 1

    rfc_count = sum(1 for _s in active_servers if _s.life == "READY_FOR_CUTOVER")

    def _lcard(color, key, label, n, desc, inventory_filter=None):
        target = (f'data-sheet="all" data-filter="{inventory_filter}"' if inventory_filter
                  else f'data-lsheet="{key}"')
        return (f'<button class="lcard" style="--lc:{color}" {target}>'
                f'<span class="ll">{esc(label)}</span><span class="lv">{n}</span>'
                f'<span class="ld">{esc(desc)}</span></button>')
    launch_summary = (
        '<div class="sec-h">Migration Status</div>'
        '<div class="lcards">'

        + _lcard(
        "#16A34A",
        "success",
        "Ready For Test",
        active_counts["ready"],
        "100% replicated; active only",
        "ready"
        )

        + _lcard(
        "#DC2626",
        "failed",
        "Stalled",
        active_counts["stall"],
        "Active replication stalled",
        "stall"
        )

        + _lcard(
        "#6B7280",
        "failed",
        "Stopped",
        active_counts["stop"],
        "Active replication stopped",
        "stop"
        )

        + _lcard(
        "#F59E0B",
        "running",
        "Syncing",
        active_counts["sync"],
        "Active replication in progress",
        "sync"
        )

        + _lcard(
        "#0EA5E9",
        "test",
        "Test Launch",
        lt_counts["yes"],
        "Testing"
        )

        + _lcard(
        "#8B5CF6",
        "rfc",
        "Ready For Cutover",
        rfc_count,
        "Ready"
        )

        + _lcard(
        "#FB923C",
        "prog",
        "Cutting Over",
        lc_counts["progress"],
        "In progress"
        )

        + _lcard(
        "#10B981",
        "done",
        "Cutover Completed",
        lc_counts["done"],
        "Completed"
        )

        + '</div>'
        )

    stage_n = {
        "test": lt_counts["yes"],
        "rfc": sum(1 for _s in active_servers if _s.life == "READY_FOR_CUTOVER"),
        "prog": lc_counts["progress"],
        "done": lc_counts["done"],
    }
    launch_rows = []
    for _s in sorted(active_servers, key=lambda x: x.name.lower()):
        lt, lc = launch_test_key(_s), launch_cut_key(_s)
        test_pill = f'<span class="st {"st-ready" if lt == "yes" else "st-stop"}">{LAUNCH_TEST_LABEL[lt]}</span>'
        cut_pill = f'<span class="st {LAUNCH_CUT_CLASS[lc]}">{LAUNCH_CUT_LABEL[lc]}</span>'
        launch_rows.append(
            f'<tr data-lt="{lt}" data-lc="{lc}" data-life="{esc(_s.life)}"><td class="host">{esc(_s.name)}</td>'
            f'<td class="mono">{esc(_s.ip)}</td><td>{esc(_s.os)}</td>'
            f'<td>{esc(_s.life.replace("_", " ").capitalize())}</td>'
            f'<td>{test_pill}</td><td class="mono">{esc(_s.test_id) if _s.test_id else "<span class=muted>&mdash;</span>"}</td>'
            f'<td>{cut_pill}</td><td class="mono">{esc(_s.cut_id) if _s.cut_id else "<span class=muted>&mdash;</span>"}</td></tr>')

    def _stage(key, label, n, arrow=True):
        box = (f'<button class="flow-step" data-lsheet="{key}"><span class="fs-lbl">{label}</span>'
               f'<span class="fs-n">{n}</span></button>')
        return box + ('<span class="flow-arrow">&rarr;</span>' if arrow else "")
    flow = ('<div class="flow">'
            + _stage("test", "Test Launch", stage_n["test"])
            + _stage("rfc", "Ready for Cutover", stage_n["rfc"])
            + _stage("prog", "Cutover in Progress", stage_n["prog"])
            + _stage("done", "Cutover Completed", stage_n["done"], arrow=False)
            + '</div>')
    launch_sheet = (
        '<section class="sheet" id="launch"><div class="wrap">'
        '<div class="shdr"><div><div class="shdr-title">2.5 Launch Status</div>'
        '<div class="shdr-sub">Active servers only. Archived servers represent completed MGN migrations and are excluded from launch-stage counts and rows. '
        'Test Launch means the lifecycle is Testing or Ready for cutover, followed by Ready for Cutover, Cutover in Progress, and Cutover Completed.</div></div>'
        f'<span class="shdr-pill">{active_count} active servers</span></div>'
        + flow +
        '<div class="fbar"><div class="seg" id="launch-filters">'
        f'<button data-lfilter="all" aria-pressed="true">All <em>{active_count}</em></button>'
        f'<button data-lfilter="test" aria-pressed="false">Test Launch <em>{stage_n["test"]}</em></button>'
        f'<button data-lfilter="rfc" aria-pressed="false">Ready for Cutover <em>{stage_n["rfc"]}</em></button>'
        f'<button data-lfilter="prog" aria-pressed="false">Cutover in Progress <em>{stage_n["prog"]}</em></button>'
        f'<button data-lfilter="done" aria-pressed="false">Cutover Completed <em>{stage_n["done"]}</em></button>'
        '</div><input class="srch" id="lsrch" type="search" placeholder="Search server or IP">'
        '<button class="act-btn" data-export="tbl-launch">&#128229; Export to Excel</button></div>'
        '<div class="tbl-wrap"><div class="tbl-scroll"><table class="dt" id="tbl-launch"><thead><tr>'
        '<th>Server</th><th>Source IP</th><th>Operating system</th><th>Lifecycle status</th>'
        '<th>Test launch</th><th>Test instance ID</th><th>Cutover status</th><th>Cutover instance ID</th></tr></thead><tbody>'
        + "\n".join(launch_rows) +
        '</tbody></table></div></div></div></section>\n\n')

    date_groups = mgn_date_groups(cur)
    date_html, date_rows, n_days = mgn_date_html(cur, date_groups)
    stall_names = ", ".join(s.name for s in stalled) or "none"
    running_rows = "\n".join(row_all(s) for s in active_servers if s.cat in ("ready", "sync")) \
        or '<tr><td colspan="8" class="muted">No active running servers</td></tr>'
    success_rows = "\n".join(row_all(s) for s in active_servers if s.cat == "ready") \
        or '<tr><td colspan="8" class="muted">No active successful servers</td></tr>'
    archived_insights_html = mgn_archived_insights_html(archived_servers)
    archived_rows = (
    "\n".join(
        f"""
        <tr>
        <td class="host">{esc(s.name)}</td>
        <td>{esc(s.os)}</td>
        <td class="mono">{esc(s.ip)}</td>
        <td>{esc(s.start)}</td>
        <td>{s.sync}%</td>
        <td>{esc(repl_status(s))}</td>
        <td>{esc(launch_status(s))}</td>
        <td><span class="st st-ready">Migration Completed (Archived)</span></td>
        </tr>
        """
        for s in archived_servers
    )
    or '''
    <tr>
        <td colspan="7" class="muted" style="text-align:center">
            No archived servers found
        </td>
    </tr>
    '''
    )
    body = f"""
<header class="hdr">
  <div class="hdr-logos"><span class="brand-text">CONCIERTO</span></div>
  <div class="hdr-title"><b>{esc(title)}</b><span>Generated {esc(generated)}</span></div>
  <div class="hdr-right"><button class="act-btn" id="btn-export">Export executive summary</button><img src="{right_logo}" alt="Client"></div>
</header>

<div class="layout">
  <nav class="sidebar">
    <div class="nav-sec">Report</div>
    <button class="nav-item active" data-sheet="summary"><span class="nav-icon">&#128202;</span><span class="nav-lbl">1. Overall Summary</span></button>
    <div class="nav-sec">2. Detail</div>
    <button class="nav-item" data-sheet="all"><span class="nav-icon">&#128451;</span><span class="nav-lbl">2.1 Inventory Master</span><span class="nav-count">{total}</span></button>
    <button class="nav-item" data-sheet="success"><span class="nav-icon">&#9989;</span><span class="nav-lbl">2.2 Successful</span><span class="nav-count">{active_counts['ready']}</span></button>
    <button class="nav-item" data-sheet="running"><span class="nav-icon">&#9654;</span><span class="nav-lbl">2.3 Running</span><span class="nav-count">{active_run_n}</span></button>
    <button class="nav-item" data-sheet="datewise"><span class="nav-icon">&#128197;</span><span class="nav-lbl">2.4 Date-wise</span><span class="nav-count">{n_days}</span></button>
    <button class="nav-item" data-sheet="launch"><span class="nav-icon">&#128640;</span><span class="nav-lbl">2.5 Launch status</span><span class="nav-count">{total}</span></button>
    <button class="nav-item" data-sheet="failed">
    <span class="nav-icon">&#9888;</span>
    <span class="nav-lbl">2.6 Failed</span>
    <span class="nav-count">
        {active_fail_n}
    </span>
    </button>
    <button class="nav-item" data-sheet="archived">
    <span class="nav-icon">&#128452;</span>
    <span class="nav-lbl">
        2.7 Archived Inventory
    </span>
    <span class="nav-count">
        {archived_count}
    </span>
    </button>
    {ec2_nav}
  </nav>

  <main class="content">
    <section class="sheet active" id="summary"><div class="wrap">
      <div class="shdr"><div><div class="shdr-title">1. Overall Summary</div>
        <div class="shdr-sub">Replication status of {total} source servers in AWS Application Migration Service: {counts['ready']} ready for test, {counts['sync']} syncing, {counts['stall']} stalled, {counts['stop']} stopped.</div></div>
      </div>

      <div class="kpis">
        {summary_kpis}
      </div>
      {launch_summary}
      {lifecycle_states_html}

      {charts_html}
      {lifecycle_html}
      {attention_row}
      {date_html}
      <div class="grid2">
        <div class="card">
          <div class="card-h">Key findings</div>
          <ul class="findings">
            {findings_html}
          </ul>
        </div>
      </div>

      <div class="card">
        <div class="card-h">Changes since previous export</div>
        <ul class="findings">
          {changes_html}
        </ul>
      </div>
    </div></section>

    <section class="sheet" id="all"><div class="wrap">
      <div class="shdr"><div><div class="shdr-title">2.1 Inventory Master</div>
        <div class="shdr-sub">Full replication list from the MGN export, in export order. Use the filters or search to narrow the list.</div></div>
        <span class="shdr-pill">{total} servers</span></div>
      <div class="kpis">{inv_kpis}</div>
      <div class="active-filter" id="af" hidden><span id="af-text"></span><button id="af-clear">Clear filter</button></div>
      <div class="fbar">
        <div class="seg" id="filters">
          {filter_btns}
        </div>
        <input class="srch" id="srch" type="search" placeholder="Search server or IP">
        <button class="act-btn" data-export="tbl-all">&#128229; Export to Excel</button>
      </div>
      <div class="tbl-wrap"><div class="tbl-scroll">
        <table class="dt" id="tbl-all"><thead><tr>
          <th>Server</th><th>OS</th><th>Source IP</th><th>Replication Start (UTC)</th><th>Sync</th><th>Replication Status</th><th>Lifecycle Status</th><th>Status</th>
        </tr></thead><tbody>
          {rows_all}
        </tbody></table>
      </div></div>
      <p class="note">Sync % is the MGN value at export time. Compare two exports to confirm whether a stalled server is really stuck.</p>
    </div></section>
    <section class="sheet" id="success"><div class="wrap">
      <div class="shdr"><div><div class="shdr-title">2.2 Successful Servers</div>
        <div class="shdr-sub">Servers at 100% in continuous replication. They are ready for test.</div></div>
        <span class="shdr-pill">{active_counts['ready']} active servers</span></div>
      <div class="tbl-wrap"><div class="tbl-scroll">
        <table class="dt"><thead><tr>
          <th>Server</th><th>OS</th><th>Source IP</th><th>Replication Start (UTC)</th><th>Sync</th><th>Replication Status</th><th>Lifecycle Status</th><th>Status</th>
        </tr></thead><tbody>
          {success_rows}
        </tbody></table>
      </div></div>
    </div></section>

    <section class="sheet" id="running"><div class="wrap">
      <div class="shdr"><div><div class="shdr-title">2.3 Running Servers</div>
        <div class="shdr-sub">Servers with replication running: successful servers plus servers still syncing. Stalled and stopped servers are excluded.</div></div>
        <span class="shdr-pill">{active_run_n} active servers</span></div>
      <div class="tbl-wrap"><div class="tbl-scroll">
        <table class="dt"><thead><tr>
          <th>Server</th><th>OS</th><th>Source IP</th><th>Replication Start (UTC)</th><th>Sync</th><th>Replication Status</th><th>Lifecycle Status</th><th>Status</th>
        </tr></thead><tbody>
          {running_rows}
        </tbody></table>
      </div></div>
    </div></section>

    <section class="sheet" id="datewise"><div class="wrap">
      <div class="shdr"><div><div class="shdr-title">2.4 Date-wise Servers</div>
        <div class="shdr-sub">Servers grouped by the date their replication started (UTC), with the status of each group.</div></div>
        <span class="shdr-pill">{n_days} dated groups</span></div>
      <div class="tbl-wrap"><div class="tbl-scroll">
        <table class="dt"><thead><tr><th>Start date</th><th class="C">Servers</th><th class="C">Ready</th><th class="C">Syncing</th><th class="C">Stalled</th><th class="C">Stopped</th><th class="C">Ready %</th></tr></thead><tbody>
          {date_rows}
        </tbody></table>
      </div></div>
    </div></section>
{launch_sheet}

<section class="sheet" id="failed">
<div class="wrap">

<div class="shdr">
<div>
<div class="shdr-title">2.6 Failed Servers</div>
<div class="shdr-sub">
Active servers that are stalled or have never started replication. Archived (migration-completed) servers are excluded.
</div>
</div>

<span class="shdr-pill">
{active_fail_n} active servers
</span>
</div>

<div class="tbl-wrap">
<div class="tbl-top">
Stalled replication ({active_counts['stall']})
</div>
<div class="tbl-scroll">
{stall_table}
</div>
</div>

<div class="tbl-wrap">
<div class="tbl-top">
Stopped, never started ({active_counts['stop']})
</div>
<div class="tbl-scroll">
{stop_table}
</div>
</div>

<p class="note">
Stalled servers: {esc(stall_names)}.
Stopped servers have no replication start.
Check whether each one completed agent installation and registration,
and whether any duplicates a server that is already replicating.
</p>

</div>
</section>

<section class="sheet" id="archived">
<div class="wrap">

<div class="shdr">
<div>
<div class="shdr-title">
2.7 Archived Server Inventory
</div>

<div class="shdr-sub">
Migration-completed servers archived by AWS MGN. Retained here for audit and historical reference.
</div>
</div>

<span class="shdr-pill">
{archived_count} Archived Servers
</span>
</div>

<div class="kpis">

<div class="kpi">
<div class="lbl">Archived Servers</div>
<div class="v">{archived_count}</div>
<div class="h">Migration Completed</div>
</div>

<div class="kpi">
<div class="lbl">Active Servers</div>
<div class="v">{active_count}</div>
<div class="h">Migration Scope</div>
</div>

</div>

{archived_insights_html}

<div class="card">

<div class="card-h">
Archived Servers Summary
</div>

<p>
Archived means the MGN migration is completed. These servers are excluded from active replication, launch, cutover, and readiness counts, and remain listed here for audit history.
</p>

</div>
<div class="fbar">

<input
 class="srch"
 id="arch-srch"
 type="search"
 placeholder="Search hostname, IP, OS ..."
>

<button
 class="act-btn"
 data-export="tbl-archived">
&#128229; Export to Excel
</button>

</div>
<div class="active-filter" id="arch-filter-status" hidden><span></span><button id="arch-filter-clear">Clear chart filter</button></div>

<div class="tbl-wrap">

<div class="tbl-top">
Archived Server Inventory
</div>

<div class="tbl-scroll">

<table class="dt" id="tbl-archived">

<thead>
<tr>
<th>Server</th>
<th>OS</th>
<th>Source IP</th>
<th>Replication Start</th>
<th>Sync %</th>
<th>Replication Status</th>
<th>Lifecycle</th>
<th>Migration status</th>
</tr>
</thead>

<tbody>
{archived_rows}
</tbody>

</table>

</div>
</div>

</div>
</section>

{ec2_sheet}
</main>
</div>

"""
    css = CSS_HEAD.replace("</style>", EC2_CSS + "</style>", 1) if ec2 else CSS_HEAD
    js = JS_TAIL.replace("</body>", EC2_JS + "</body>", 1) if ec2 else JS_TAIL
    return css + body + js


CSS_HEAD = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>AWS MGN Migration Status Report</title>
<link href="https://fonts.googleapis.com/css2?family=Poppins:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<style>
:root{--navy:#0b1f4f;--ink:#0f1b3d;--muted:#64749a;--line:#dbe3f1;--bg:#e9eef8;--card:#ffffff;
--blue:#2563eb;--blue2:#1d4ed8;--cyan:#06b6d4;--ok:#16a34a;--warn:#d97706;--bad:#dc2626;--grey:#8190b0}
*{box-sizing:border-box;margin:0;padding:0}
html,body{height:100%}
body{display:flex;flex-direction:column;font-family:'Poppins','Segoe UI',Arial,sans-serif;background:var(--bg);color:var(--ink);font-size:13px;overflow:hidden}
button,input,select{font:inherit}
.hdr{position:relative;flex:none;height:76px;background:#fff;display:flex;align-items:center;justify-content:space-between;gap:18px;padding:0 26px;z-index:300}
.hdr::after{content:'';position:absolute;left:0;right:0;bottom:0;height:3px;background:linear-gradient(90deg,#06b6d4,#2563eb)}
.hdr-logos img{height:34px;width:auto;display:block}
.brand-text{font-size:20px;font-weight:800;color:var(--navy);letter-spacing:1.2px;white-space:nowrap}
.hdr-title{flex:1;text-align:right;padding-right:12px}
.hdr-title b{display:block;font-size:19px;font-weight:800;color:var(--navy);letter-spacing:-.2px}
.hdr-title span{display:block;font-size:10.5px;letter-spacing:1.6px;text-transform:uppercase;color:var(--muted);font-weight:600}
.hdr-right{display:flex;align-items:center;gap:16px}
.hdr-right img{height:40px;width:auto;display:block}
.act-btn{background:linear-gradient(90deg,#06b6d4,#2563eb);color:#fff;border:0;font-weight:700;font-size:13px;padding:11px 20px;border-radius:9px;cursor:pointer;white-space:nowrap;box-shadow:0 6px 14px rgba(37,99,235,.25)}
.act-btn:hover{filter:brightness(1.06)}
.layout{flex:1;min-height:0;display:flex}
.sidebar{width:262px;flex-shrink:0;background:#fff;border-right:1px solid var(--line);overflow-y:auto;padding:14px 12px}
.nav-sec{padding:16px 12px 8px;font-size:10px;font-weight:800;color:var(--muted);text-transform:uppercase;letter-spacing:1.3px}
.nav-item{display:flex;align-items:center;gap:12px;width:100%;text-align:left;border:0;background:transparent;padding:11px 12px;margin:2px 0;border-radius:10px;font-size:14px;font-weight:600;color:var(--navy);cursor:pointer}
.nav-item:hover{background:#f1f5fd}
.nav-item.active{background:linear-gradient(90deg,#2563eb,#1d4ed8);color:#fff;box-shadow:0 6px 14px rgba(37,99,235,.28)}
.nav-icon{width:34px;height:34px;border-radius:10px;display:flex;align-items:center;justify-content:center;font-size:15px;background:#eef4ff;flex-shrink:0}
.nav-item.active .nav-icon{background:rgba(255,255,255,.18)}
.nav-lbl{flex:1;min-width:0}
.nav-count{font-size:11px;font-weight:700;background:#eef2f9;color:#3b4a6b;padding:3px 10px;border-radius:999px}
.nav-item.active .nav-count{background:rgba(255,255,255,.25);color:#fff}
.content{flex:1;min-width:0;overflow-y:auto;padding:24px 28px 40px}
.wrap{max-width:1320px;margin:0 auto}
.sheet{display:none}.sheet.active{display:block}
.shdr{position:relative;overflow:hidden;background:linear-gradient(100deg,#0b1f5c 0%,#0b2a6f 55%,#0a1a3f 100%);border-radius:14px;padding:22px 26px;margin-bottom:18px;display:flex;align-items:center;justify-content:space-between;gap:16px;box-shadow:0 10px 24px rgba(11,31,79,.22)}
.shdr-title{font-size:23px;font-weight:800;color:#fff;letter-spacing:-.2px}
.shdr-sub{font-size:13px;color:rgba(255,255,255,.78);margin-top:4px;max-width:900px;line-height:1.5}
.shdr-pill{font-size:13px;font-weight:700;color:#fff;background:rgba(255,255,255,.12);border:1px solid rgba(255,255,255,.2);border-radius:999px;padding:8px 16px;white-space:nowrap}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:14px;margin-bottom:18px}
.kpi{position:relative;overflow:hidden;background:#fff;border:1px solid var(--line);border-radius:12px;padding:16px 18px 15px;box-shadow:0 2px 8px rgba(15,27,61,.05);width:100%;text-align:left;font:inherit;color:inherit}
.kpi::before{content:'';position:absolute;left:0;right:0;top:0;height:4px;background:linear-gradient(90deg,#06b6d4,#2563eb)}
button.kpi{cursor:pointer}
button.kpi:hover{box-shadow:0 8px 18px rgba(37,99,235,.14)}
.kpi .lbl{font-size:10.5px;font-weight:700;text-transform:uppercase;letter-spacing:.9px;color:#3b4a6b;line-height:1.35;min-height:28px}
.kpi .v{font-size:28px;font-weight:800;color:var(--navy);margin-top:6px}
.kpi .h{font-size:11px;color:var(--muted);margin-top:4px}
.grid2{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.2fr);gap:14px;margin-bottom:14px}
.card{background:#fff;border:1px solid var(--line);border-radius:14px;padding:18px 20px;box-shadow:0 2px 8px rgba(15,27,61,.05);margin-bottom:14px}
.card-h{font-size:12px;font-weight:800;color:var(--navy);margin-bottom:12px;text-transform:uppercase;letter-spacing:.9px}
.donut-wrap{display:flex;align-items:center;gap:22px;flex-wrap:wrap}
.legend{display:grid;gap:9px;font-size:12px;color:var(--muted);flex:1;min-width:180px}
.legend div{display:flex;align-items:center;gap:8px}
.legend i{width:10px;height:10px;border-radius:3px;display:inline-block}
.legend b{margin-left:auto;color:var(--navy)}
.hl-list{list-style:none;display:grid;gap:10px}
.findings{list-style:none;display:grid;gap:10px}
.findings li{display:flex;gap:12px;align-items:flex-start;font-size:12.5px;line-height:1.5;padding:11px 14px;border:1px solid var(--line);border-radius:10px;background:#f7f9fe}
.tick{flex:none;width:22px;height:22px;border-radius:50%;display:inline-flex;align-items:center;justify-content:center;font-size:11px;font-weight:800}
.tick.ok{background:#dcfce7;color:var(--ok)}.tick.warn{background:#fef3c7;color:var(--warn)}.tick.bad{background:#fee2e2;color:var(--bad)}.tick.info{background:#e6edfb;color:var(--blue)}
.fbar{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:14px;background:#fff;border:1px solid var(--line);border-radius:14px;padding:14px 16px;box-shadow:0 2px 8px rgba(15,27,61,.05)}
.seg{display:inline-flex;background:#f1f5fd;border:1px solid var(--line);border-radius:10px;padding:3px;gap:3px}
.seg button{border:0;background:transparent;font-size:12px;font-weight:700;color:var(--muted);padding:7px 13px;border-radius:8px;cursor:pointer;white-space:nowrap}
.seg button[aria-pressed=true]{background:#fff;color:var(--blue);box-shadow:0 1px 4px rgba(15,27,61,.1)}
.seg button em{font-style:normal;font-size:10.5px;font-weight:800;background:#e3eaf7;border-radius:999px;padding:1px 7px;margin-left:3px}
.seg button[aria-pressed=true] em{background:var(--blue);color:#fff}
.srch{border:1px solid #c9d4e8;border-radius:10px;padding:9px 14px;font-size:13px;outline:none;width:340px;background:#fff;color:var(--ink)}
.srch:focus{border-color:var(--blue);box-shadow:0 0 0 3px rgba(37,99,235,.12)}
.fbar .act-btn{margin-left:auto}
.tbl-wrap{background:#fff;border:1px solid var(--line);border-radius:14px;overflow:hidden;box-shadow:0 2px 8px rgba(15,27,61,.05);margin-bottom:14px}
.tbl-top{padding:12px 18px;border-bottom:1px solid var(--line);font-size:12.5px;font-weight:800;color:var(--navy);text-transform:uppercase;letter-spacing:.8px}
.tbl-scroll{overflow:auto;max-height:calc(100vh - 340px)}
table.dt{width:100%;border-collapse:collapse;font-size:12.5px}
.dt thead{position:sticky;top:0;z-index:2}
.dt thead tr{background:linear-gradient(90deg,#1e3a8a,#0b1f5c)}
.dt th{padding:12px 14px;text-align:left;font-size:12px;font-weight:700;color:#fff;white-space:nowrap}
.dt th.C,.dt td.C{text-align:center}
.dt tbody tr:nth-child(even){background:#f5f8ff}
.dt tbody tr:hover{background:#e8f0fd}.dt tbody tr.grand-total{font-weight:800;background:#e8eefb;border-top:2px solid #1d4ed8}.dt tbody tr.grand-total td{color:#0b1f4f}
.dt tbody tr[hidden]{display:none}
.dt td{padding:11px 14px;border-bottom:1px solid #e8edf7;white-space:nowrap;color:var(--ink)}
.dt td.host{font-weight:700;color:var(--navy)}
.mono{font-family:ui-monospace,Consolas,monospace;font-size:12px}
.muted{color:var(--muted)}
.pct{display:inline-flex;align-items:center;gap:8px}
.bar{width:74px;height:6px;background:#e3eaf7;border-radius:4px;overflow:hidden}
.bar i{display:block;height:100%;background:linear-gradient(90deg,#06b6d4,#2563eb)}
.st{display:inline-flex;align-items:center;gap:6px;padding:4px 11px;border-radius:999px;font-size:11px;font-weight:700;white-space:nowrap}
.st::before{content:'';width:6px;height:6px;border-radius:50%;background:currentColor}
.st-ready{background:#dcfce7;color:#15803d}
.st-sync{background:#dbeafe;color:#1d4ed8}
.st-stall{background:#fee2e2;color:#b91c1c}
.st-stop{background:#eceff6;color:#5b6b8c}
.st-done{background:#dcfce7;color:#15803d}.st-pend{background:#fef3c7;color:#b45309}.st-desc{background:#eceff6;color:#5b6b8c}
.active-filter{display:flex;align-items:center;gap:10px;background:#eaf1ff;border:1px solid #c8d8fb;color:var(--blue);border-radius:999px;padding:6px 6px 6px 14px;font-size:12px;font-weight:700;width:max-content;margin-bottom:12px}
.active-filter button{border:0;background:#fff;color:var(--blue);border-radius:999px;padding:3px 11px;font-size:11px;font-weight:700;cursor:pointer}
.active-filter button:hover{background:var(--blue);color:#fff}
.col-card .cols{display:flex;align-items:flex-end;justify-content:space-around;gap:6px;height:200px;padding-top:6px}
.col-item{flex:1;height:100%;display:flex;flex-direction:column;align-items:center;justify-content:flex-end;gap:4px;background:none;border:0;cursor:pointer;font:inherit;color:inherit;min-width:0}
.col-total{font-size:11px;font-weight:800;color:var(--navy)}
.col-stack{width:70%;max-width:44px;height:100%;display:flex;flex-direction:column;justify-content:flex-end;background:#eef2fb;border:1px solid #d8e1f2;border-radius:8px 8px 2px 2px;overflow:hidden}
.col-solid{display:block;width:100%;border-radius:6px 6px 2px 2px}
.col-stack.stacked{display:flex;flex-direction:column-reverse}
.col-stack.stacked i{display:block;width:100%}
.col-lbl{font-size:10px;color:var(--muted);text-align:center;line-height:1.2;min-height:24px}
.col-pct{font-size:10px;color:var(--muted);font-weight:700}
.col-legend{display:flex;gap:16px;justify-content:center;font-size:11px;color:var(--muted);margin-top:6px;flex-wrap:wrap}
.col-legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px;vertical-align:middle}
.chart-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin-bottom:14px}
.chart-grid.two{grid-template-columns:repeat(2,minmax(0,1fr))}
.chart-foot{font-size:11px;color:var(--muted);margin-top:10px}
.arch-chart-scroll{width:100%;overflow-x:auto;overflow-y:hidden}
.arch-day-svg{display:block;width:100%;min-width:680px;height:auto}
.arch-os-svg{display:block;width:100%;min-width:620px;height:auto}
.archived-chart-grid .card{min-width:0}
.note{font-size:11.5px;color:var(--muted);margin-top:8px;line-height:1.5}
.life-card .life-tiles{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.life-tile{border:1px solid var(--line);border-top-width:4px;border-radius:12px;padding:14px 16px;background:#f7f9fe;text-align:left;cursor:pointer;display:flex;flex-direction:column;gap:3px;font:inherit;color:var(--ink)}
.life-tile.ok{border-top-color:#16a34a}.life-tile.no{border-top-color:#8190b0}
.life-tile:hover{box-shadow:0 8px 18px rgba(37,99,235,.14)}
.life-tile span{font-size:10.5px;font-weight:700;text-transform:uppercase;letter-spacing:.8px;color:var(--muted)}
.life-tile b{font-size:26px;font-weight:800;color:var(--navy)}
.life-tile em{font-style:normal;font-size:11px;color:var(--muted)}
.split{display:flex;height:10px;border-radius:999px;overflow:hidden;margin-top:14px;background:#e3eaf7}
.split i{display:block;height:100%}
.alerts{display:grid;gap:8px;max-height:420px;overflow:auto}
.alert{display:flex;gap:12px;align-items:flex-start;text-align:left;width:100%;border:1px solid var(--line);border-radius:10px;padding:11px 14px;background:#fff;cursor:pointer;font:inherit;color:var(--ink)}
.alert.bad{border-left:4px solid var(--bad)}.alert.warn{border-left:4px solid var(--warn)}
.alert:hover{background:#f5f8ff}
.alert .dot{width:9px;height:9px;border-radius:50%;margin-top:5px;flex:none;background:var(--warn)}
.alert.bad .dot{background:var(--bad)}
.alert>div{display:grid;gap:3px}
.alert b{font-size:12.5px;color:var(--navy)}
.alert>div>span{font-size:11.5px;color:var(--muted);line-height:1.45}
.allclear{font-size:12.5px;color:var(--ok);padding:10px 4px}
.rlist{display:grid;gap:8px}
.rrow{display:grid;grid-template-columns:minmax(0,1fr) 150px 46px;align-items:center;gap:10px;background:#f7f9fe;border:1px solid var(--line);border-radius:10px;padding:9px 12px;cursor:pointer;font:inherit;text-align:left;color:var(--navy)}
.rrow:hover{background:#eef4ff}
.rrow b{text-align:right}
.trk{display:block;height:8px;background:#e3eaf7;border-radius:4px;overflow:hidden}
.trk i{display:block;height:100%;background:linear-gradient(90deg,#06b6d4,#2563eb)}
.rrow.repl{grid-template-columns:minmax(0,1fr) minmax(0,1.3fr) 118px}
.rrow.repl b{display:flex;justify-content:flex-end;align-items:baseline;gap:8px;font-size:13px;color:var(--navy)}
.rrow.repl b em{font-style:normal;font-size:11px;font-weight:700;color:var(--muted);min-width:34px;text-align:right}
.sec-h{font-size:12px;font-weight:800;color:var(--navy);text-transform:uppercase;letter-spacing:1px;margin:4px 2px 10px}
.lcards{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin-bottom:18px}
.lcards.five{grid-template-columns:repeat(5,minmax(0,1fr))}
@media(max-width:1200px){.lcards.five{grid-template-columns:repeat(3,minmax(0,1fr))}}
.lcard{position:relative;background:#151f32;border:1px solid #26324a;border-radius:12px;padding:18px 20px 18px 26px;text-align:left;cursor:pointer;font:inherit;color:#fff;display:flex;flex-direction:column;gap:6px;box-shadow:0 6px 18px rgba(8,14,30,.22);transition:transform .15s,border-color .15s}
.lcard::before{content:'';position:absolute;left:0;top:0;bottom:0;width:5px;background:var(--lc);border-radius:12px 0 0 12px}
.lcard:hover{transform:translateY(-2px);border-color:var(--lc)}
.ll{font-size:14px;font-weight:600;color:#c9d3ea}
.lv{font-size:34px;font-weight:800;color:#fff;line-height:1.05}
.ld{font-size:12px;color:#8b97b5;line-height:1.45}
.chart{font:inherit;color:inherit;width:100%;cursor:pointer;text-align:center;display:flex;flex-direction:column;transition:box-shadow .18s,transform .18s}
.chart:hover{box-shadow:0 8px 18px rgba(37,99,235,.14);transform:translateY(-2px)}
.chart .card-h{text-align:center}
.chart-body{display:flex;flex-direction:column;align-items:center;gap:12px;flex:1}
.chart-legend{list-style:none;padding:0;margin:0;display:grid;gap:6px;font-size:12.5px;color:var(--muted);text-align:center;width:100%}
.chart-legend li{list-style:none}
.chart-legend b{color:var(--navy);margin-left:4px}
.hbars{display:grid;gap:9px;width:100%;margin-top:4px}
.hbar{display:grid;grid-template-columns:minmax(0,1fr) 110px 38px;gap:10px;align-items:center;font-size:12px;text-align:left}
.hb-name{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--navy);font-weight:600}
.hb-track{height:8px;background:#e3eaf7;border-radius:4px;overflow:hidden;display:block}
.hb-track i{display:block;height:100%;background:linear-gradient(90deg,#f87171,#dc2626);border-radius:4px}
.hbar b{text-align:right;color:var(--navy)}
.rrow.life{grid-template-columns:minmax(0,1fr) minmax(0,1.3fr) 118px}
.rrow.life b{display:flex;justify-content:flex-end;align-items:baseline;gap:8px;font-size:13px;color:var(--navy)}
.rrow.life b em{font-style:normal;font-size:11px;font-weight:700;color:var(--muted);min-width:34px;text-align:right}
.flow{display:flex;align-items:stretch;gap:10px;flex-wrap:wrap;margin-bottom:16px}
.flow-step{flex:1;min-width:170px;background:#151f32;border:1px solid #26324a;border-radius:12px;padding:16px 18px;text-align:left;cursor:pointer;font:inherit;color:#fff;display:flex;flex-direction:column;gap:6px}
.flow-step:hover{border-color:var(--blue)}
.fs-lbl{font-size:13px;font-weight:600;color:#c9d3ea}
.fs-n{font-size:30px;font-weight:800;color:#fff;line-height:1}
.flow-arrow{align-self:center;font-size:22px;font-weight:800;color:var(--blue)}
.dt thead th{cursor:pointer;user-select:none}
.dt thead th:hover{background:rgba(255,255,255,.08)}
.dt thead th.sorted-asc::after{content:' \25B2';font-size:9px;opacity:.9}
.dt thead th.sorted-desc::after{content:' \25BC';font-size:9px;opacity:.9}
.zoombar{position:fixed;right:18px;bottom:14px;display:flex;align-items:center;gap:8px;background:#fff;border:1px solid var(--line);border-radius:999px;padding:4px 10px;box-shadow:0 6px 16px rgba(15,27,61,.12);z-index:500;font-size:11px;color:var(--muted)}
.zoombar button{border:0;background:#eef2fb;color:var(--navy);width:24px;height:24px;border-radius:50%;font-weight:800;cursor:pointer}
.zoombar button:hover{background:var(--blue);color:#fff}
@media(max-width:860px){body{overflow:auto}.layout{flex-direction:column}.sidebar{width:auto;display:flex;overflow-x:auto;padding:6px}.nav-sec,.nav-count{display:none}.nav-item{width:auto;white-space:nowrap}.grid2{grid-template-columns:1fr}.chart-grid{grid-template-columns:1fr}.hdr-title{display:none}}
@media print{@page{size:A4 landscape;margin:9mm}*{-webkit-print-color-adjust:exact;print-color-adjust:exact}html,body{height:auto;overflow:visible}body{display:block}
.sidebar,.fbar,.zoombar,.act-btn{display:none!important}.layout{display:block}.content{overflow:visible}.sheet{display:block!important;page-break-before:always}.tbl-scroll{max-height:none;overflow:visible}.dt thead{position:static}}
</style>
</head>
<body>"""

JS_TAIL = """
<div class="zoombar"><button id="z-out" aria-label="Zoom out">&minus;</button><span id="z-val">100%</span><button id="z-in" aria-label="Zoom in">+</button></div>
<script>
(function(){
  const $=(s,r=document)=>r.querySelector(s), $$=(s,r=document)=>Array.from(r.querySelectorAll(s));
  let z=100;
  function setZoom(v){
    z=Math.min(150,Math.max(60,v));
    document.body.style.zoom=(z/100);
    $('#z-val').textContent=z+'%';
  }
  function exportTable(id,fileName){
    const t=document.getElementById(id); if(!t) return;
    const rows=[Array.from(t.querySelectorAll('thead th')).map(th=>th.textContent.trim())];
    t.querySelectorAll('tbody tr').forEach(tr=>{
      if(tr.hidden) return;
      rows.push(Array.from(tr.querySelectorAll('td')).map(td=>td.textContent.trim()));
    });
    const csv=rows.map(r=>r.map(c=>'"'+String(c).replace(/"/g,'""')+'"').join(',')).join(String.fromCharCode(13,10));
    const blob=new Blob([String.fromCharCode(65279)+csv],{type:'text/csv;charset=utf-8'});
    const a=document.createElement('a');
    a.href=URL.createObjectURL(blob); a.download=fileName;
    document.body.appendChild(a); a.click(); a.remove();
  }
  // Click a column heading to sort; click again to reverse the order.
  function sortKey(text){
    const t=(text||'').trim();
    if(t===''||t==='\\u2014'||t==='-') return {n:null,s:''};
    const pct=t.match(/^(-?\\d+(?:\\.\\d+)?)\\s*%$/);
    if(pct) return {n:parseFloat(pct[1]),s:t};
    const date=t.match(/^(\\d{4})-(\\d{2})-(\\d{2})/);
    if(date) return {n:Date.parse(date[1]+'-'+date[2]+'-'+date[3]),s:t};
    if(/^-?\\d+(\\.\\d+)?$/.test(t)) return {n:parseFloat(t),s:t};
    return {n:null,s:t.toLowerCase()};
  }
  function sortTable(th){
    const table=th.closest('table'); const idx=Array.from(th.parentNode.children).indexOf(th);
    const body=table.tBodies[0]; if(!body) return;
    const dir=(th.dataset.dir==='asc')?'desc':'asc';
    Array.from(table.tHead.querySelectorAll('th')).forEach(h=>{h.dataset.dir=''; h.classList.remove('sorted-asc','sorted-desc');});
    th.dataset.dir=dir; th.classList.add(dir==='asc'?'sorted-asc':'sorted-desc');
    const rows=Array.from(body.rows);
    rows.sort((a,b)=>{
      const ka=sortKey(a.cells[idx]?a.cells[idx].textContent:''), kb=sortKey(b.cells[idx]?b.cells[idx].textContent:'');
      let r;
      if(ka.n!==null && kb.n!==null) r=ka.n-kb.n;
      else if(ka.n!==null) r=-1;
      else if(kb.n!==null) r=1;
      else r=ka.s<kb.s?-1:(ka.s>kb.s?1:0);
      return dir==='asc'?r:-r;
    });
    rows.forEach(r=>body.appendChild(r));
  }
  document.addEventListener('click',e=>{
    const th=e.target.closest('table.dt thead th');
    if(th && !th.closest('.seg') && !th.dataset.nosort) sortTable(th);
  });
  let filter='all';
  let lfilter='all';
  function applyLaunch(){
    const q=($('#lsrch').value||'').trim().toLowerCase();
    $$('#tbl-launch tbody tr').forEach(tr=>{
      const okF=lfilter==='all'||(lfilter==='test'&&tr.dataset.lt==='yes')||(lfilter==='rfc'&&tr.dataset.life==='READY_FOR_CUTOVER')||(lfilter==='prog'&&tr.dataset.lc==='progress')||(lfilter==='done'&&tr.dataset.lc==='done');
      tr.hidden=!(okF&&(!q||tr.textContent.toLowerCase().includes(q)));
    });
    $$('#launch-filters button').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.lfilter===lfilter)));
  }
  let archivedFilter='all';
  function applyArchived(){
    const input=$('#arch-srch');
    const table=$('#tbl-archived');
    if(!input||!table) return;
    const q=(input.value||'').trim().toLowerCase();
    $$('#tbl-archived tbody tr').forEach(tr=>{
      const isEmpty=tr.querySelector('td[colspan]');
      const textOk=!q||tr.textContent.toLowerCase().includes(q);
      let filterOk=true;
      if(archivedFilter.startsWith('date:')){
        const target=archivedFilter.slice(5);
        const cell=(tr.cells[3]?.textContent||'').trim();
        filterOk=target==='none' ? (!cell||cell==='N/A') : cell.startsWith(target);
      } else if(archivedFilter.startsWith('os:')){
        const target=archivedFilter.slice(3);
        filterOk=(tr.cells[1]?.textContent||'').trim()===target;
      }
      tr.hidden=!!(!isEmpty&&!(textOk&&filterOk));
    });
    const status=$('#arch-filter-status');
    if(status){
      status.hidden=archivedFilter==='all';
      status.querySelector('span').textContent=archivedFilter.startsWith('date:')
        ? 'Chart filter: '+(archivedFilter.slice(5)==='none'?'No start date':archivedFilter.slice(5))
        : 'Chart filter: '+archivedFilter.slice(3);
    }
  }
  const LABELS={fail:'Failed servers',run:'Running servers',ready:'Ready servers',sync:'Syncing servers',
    stall:'Stalled servers',stop:'Stopped servers',
    'life:READY_FOR_TEST':'Lifecycle: Ready for test','life:NOT_READY':'Lifecycle: Not ready',
    'repl:CONTINUOUS':'Replication: Continuous','repl:INITIAL_SYNC':'Replication: Initial sync',
    'repl:INITIATING':'Replication: Initiating','repl:STALLED':'Replication: Stalled',
    'repl:STOPPED':'Replication: Stopped'};
  function match(tr){
    const st=tr.dataset.st;
    if(filter==='all') return true;
    const active=tr.dataset.archived!=='true';
    // Operational status filters from the summary show active migration scope only.
    if(['ready','sync','stall','stop','run','fail'].includes(filter) && !active) return false;
    if(filter==='fail') return st==='stall'||st==='stop';
    if(filter==='run') return st==='ready'||st==='sync';
    if(filter.startsWith('life:')) return tr.dataset.life===filter.slice(5);
    if(filter.startsWith('repl:')) return tr.dataset.repl===filter.slice(5);
    if(filter.startsWith('date:')) return tr.dataset.date===filter.slice(5);
    if(filter.startsWith('os:')) return tr.dataset.os===filter.slice(3);
    return st===filter;
  }
  function show(id){
    $$('.sheet').forEach(s=>s.classList.toggle('active',s.id===id));
    $$('.nav-item').forEach(b=>b.classList.toggle('active',b.dataset.sheet===id));
    $('.content').scrollTop=0;
  }
  function apply(){
    const q=($('#srch').value||'').trim().toLowerCase();
    $$('#tbl-all tbody tr').forEach(tr=>{
      tr.hidden=!(match(tr)&&(!q||tr.textContent.toLowerCase().includes(q)));
    });
    $$('#filters button').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.filter===filter)));
    const af=$('#af');
    af.hidden=(filter==='all');
    const dv=filter.slice(5);
    const dl=filter.startsWith('date:')?(dv==='none'?'No start date':'Started on '+dv):(filter.startsWith('os:')?'OS: '+dv:(filter.startsWith('life:')?'Lifecycle: '+dv.replace(/_/g,' ').toLowerCase():''));
    $('#af-text').textContent='Showing: '+(LABELS[filter]||dl||filter);
  }
  document.addEventListener('click',e=>{
    if(e.target.closest('#af-clear')){filter='all';apply();return;}
    const lfb=e.target.closest('#launch-filters button');
    if(lfb){lfilter=lfb.dataset.lfilter;applyLaunch();return;}
    const lrow=e.target.closest('[data-lsheet]');
    if(lrow){lfilter=lrow.dataset.lsheet;applyLaunch();show('launch');return;}
    const archChart=e.target.closest('[data-arch-filter]');
    if(archChart){archivedFilter=archChart.dataset.archFilter;applyArchived();return;}
    if(e.target.closest('#arch-filter-clear')){archivedFilter='all';applyArchived();return;}
    const f=e.target.closest('#filters button');
    if(f){filter=f.dataset.filter;apply();return;}
    const n=e.target.closest('[data-sheet]');
    if(n){filter=n.dataset.filter||'all';apply();show(n.dataset.sheet);return;}
    const ex=e.target.closest('[data-export]');
    if(ex){
      const id=ex.dataset.export;
      const name=id==='tbl-archived'?'mgn_archived_inventory_export.csv':'mgn_inventory_export.csv';
      exportTable(id,name);
      return;
    }
    if(e.target.closest('#btn-export')){exportTable('tbl-all','mgn_summary_export.csv');return;}
    if(e.target.closest('#btn-print'))window.print();
    if(e.target.closest('#z-in'))setZoom(z+10);
    if(e.target.closest('#z-out'))setZoom(z-10);
  });
  $('#srch').addEventListener('input',apply);
  $('#lsrch').addEventListener('input',applyLaunch);
  $('#arch-srch').addEventListener('input',applyArchived);
  apply();
  applyLaunch();
  applyArchived();
})();
</script>
</body>
</html>
"""




def run_mgn_dashboard(csv_path: Path, files: list, args) -> None:
    """MGN export detected: build the dashboard (charts, Successful/Running/Failed)."""
    concierto, client_logo, out = files[1], files[-2], Path(files[-1])
    cur = mgn_parse(csv_path)
    prev_path = Path(args.previous or "mgn_prev.txt")
    prev = {}
    if prev_path.exists():
        try:
            prev = mgn_parse(prev_path)
        except SystemExit:
            print(f"WARNING: could not read previous export, changes section skipped: {prev_path}", file=sys.stderr)

    latest = max((x.start for x in cur.values() if x.start != "N/A"), default="N/A")
    as_of = args.as_of or (f"Export as of {latest} UTC" if latest != "N/A" else "Latest MGN export")
    generated = args.generated or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    ec2 = None
    if getattr(args, "ec2", None):
        if not Path(args.ec2).exists():
            sys.exit(f"ERROR: EC2 file not found: {args.ec2}")
        ec2 = load_ec2(Path(args.ec2))
    page = mgn_build(cur, prev,
                     left_logo=mgn_data_uri(concierto),
                     right_logo=mgn_data_uri(client_logo),
                     title=args.title or "AWS MGN Migration Status Report",
                     subtitle="", as_of=as_of, generated=generated, ec2=ec2)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page, encoding="utf-8")
    counted = sum(1 for x in cur.values() if x.cat in ("ready", "sync", "stall", "stop", "cut"))
    assert counted == len(cur), "internal check failed: a server was not counted"
    print(f"Report written: {out.resolve()}")
    if ec2:
        print(f"EC2 instances: {len(ec2)} | Running: {sum(1 for e in ec2 if e['state'] == 'running')} | "
              f"Stopped: {sum(1 for e in ec2 if e['state'] == 'stopped')}")
    print(f"Servers: {len(cur)} | Ready: {sum(1 for x in cur.values() if x.cat == 'ready')} | "
          f"Syncing: {sum(1 for x in cur.values() if x.cat == 'sync')} | "
          f"Stalled: {sum(1 for x in cur.values() if x.cat == 'stall')} | "
          f"Stopped: {sum(1 for x in cur.values() if x.cat == 'stop')} | "
          f"Cutover completed (stalled while cutting over): {sum(1 for x in cur.values() if x.cat == 'cut')}")


def is_mgn_export(csv_path: Path) -> bool:
    first = csv_path.read_text(encoding="utf-8-sig").splitlines()[:1]
    return bool(first) and is_mgn_header(split_fields(first[0]))


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Build a branded migration status report from a tracker CSV.",
        usage="py build_report.py tracker.csv concierto.png [partner.png ...] client.png final.html [options]",
    )
    ap.add_argument("files", nargs="+",
                    help="tracker.csv concierto.png [partner.png ...] client.png final.html")
    ap.add_argument("--client-name", help="Client name (default: from the client logo file name)")
    ap.add_argument("--config", help="Optional JSON for owners, pending actions, descope reasons, stages")
    ap.add_argument("--title", help="Report title")
    ap.add_argument("--subtitle", help="Report subtitle")
    ap.add_argument("--as-of", help='Status date, e.g. "October 22, 2026"')
    ap.add_argument("--previous", help="Previous MGN export for the changes section (default: mgn_prev.txt)")
    ap.add_argument("--ec2", help="EC2 inventory CSV (NAME, INSTANCE_ID, PRIVATE_IP, STATE, LAUNCH_TIME_IST) for section 2.8")
    ap.add_argument("--generated", help="Generated timestamp for the MGN dashboard (default: now, UTC)")
    args = ap.parse_args()

    # EC2 inventory may be given positionally right after the tracker:
    #   tracker.csv ec2.csv [concierto.png] [partner.png ...] client.png final.html
    # (same as --ec2 ec2.csv). Detected by a data-file extension where a logo would be.
    if len(args.files) >= 4 and Path(args.files[1]).suffix.lower() in (".csv", ".tsv", ".txt"):
        if not args.ec2:
            args.ec2 = args.files[1]
        args.files = [args.files[0]] + args.files[2:]

    # Short form: tracker.csv client.png final.html
    # The Concierto logo (left) is then taken from concierto.png in the same folder.
    if len(args.files) == 3:
        args.files = [args.files[0], "concierto.png", args.files[1], args.files[2]]

    if len(args.files) < 4:
        ap.error("need: tracker.csv [concierto.png] client.png final.html")

    if not Path(args.files[0]).exists():
        sys.exit(f"ERROR: file not found: {args.files[0]}")
    if is_mgn_export(Path(args.files[0])):
        run_mgn_dashboard(Path(args.files[0]), args.files, args)
        return

    csv_path, out, cfg, base_dir = settings_from_args(args)
    if not csv_path.exists():
        sys.exit(f"ERROR: CSV not found: {csv_path}")

    rows = load_rows(csv_path)
    page = build_html(rows, cfg, base_dir=base_dir)

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page, encoding="utf-8")
    print(f"Report written: {out.resolve()}  ({len(rows)} hosts)")


if __name__ == "__main__":
    main()