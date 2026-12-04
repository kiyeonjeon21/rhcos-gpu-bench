"""Parsers: raw benchmark output -> metrics.json.

Parsers never invent numbers: a value that is not in the output is absent from the metrics,
and `parse_ok` is false when the output does not have the expected shape. The raw files stay in
the result directory, so a parser bug can always be fixed and the run re-parsed.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import xml.etree.ElementTree as ET

from .errors import UserError

# ---------------------------------------------------------------------------
# gpu-burn
# ---------------------------------------------------------------------------
_GB_PROGRESS = re.compile(r"proc'd:\s*(.*?)\s+errors:\s*(.*?)\s+temps:\s*(.*)$")
_GB_RESULT = re.compile(r"^\s*GPU\s+(\d+):\s+(OK|FAULTY)", re.M)
_GB_INIT = re.compile(r"Initialized device (\d+) with (\d+) MB of memory.*?using (\d+) MB of it\), using (\w+)")


def parse_gpu_burn(stdout: str) -> dict:
    per_gpu: dict = {}
    for m in _GB_INIT.finditer(stdout):
        per_gpu.setdefault(int(m.group(1)), {}).update(
            {"memory_mb": int(m.group(2)), "used_mb": int(m.group(3)), "precision": m.group(4).lower()})
    samples: dict = {}
    # gpu-burn resets its per-GPU error counters after every "Summary at" (each 10 % of the run),
    # so the total is the sum of each window's last value.
    errors: dict = {}
    window: dict = {}
    died: set = set()
    # Progress updates are separated by carriage returns; splitlines() splits on those too.
    for line in stdout.splitlines():
        if "Summary at:" in line:
            for i, v in window.items():
                errors[i] = errors.get(i, 0) + v
            window = {}
            continue
        m = _GB_PROGRESS.search(line)
        if not m:
            continue
        flops = [float(x) for x in re.findall(r"\(([\d.]+) Gflop/s\)", m.group(1))]
        errs = [int(x.split()[0]) for x in m.group(2).split(" - ") if x.strip()]
        for i, v in enumerate(flops):
            samples.setdefault(i, []).append(v)
        for i, v in enumerate(errs):
            window[i] = v
        if "DIED" in m.group(2):
            died.update(i for i, part in enumerate(m.group(2).split(" - ")) if "DIED" in part)
    for i, v in window.items():
        errors[i] = errors.get(i, 0) + v
    for m in _GB_RESULT.finditer(stdout):
        per_gpu.setdefault(int(m.group(1)), {})["result"] = m.group(2)
    for i, vals in samples.items():
        steady = [v for v in vals if v > 0]
        # The first samples include warm-up; report the median of the second half as steady state.
        half = sorted(steady[len(steady) // 2:]) or [0.0]
        per_gpu.setdefault(i, {}).update({
            "gflops_max": max(steady) if steady else 0.0,
            "gflops_steady_median": half[len(half) // 2],
            "samples": len(vals),
            "errors": errors.get(i, 0),
            "died": i in died,
        })
    gpus = [dict(index=i, **v) for i, v in sorted(per_gpu.items())]
    results = [g.get("result") for g in gpus]
    return {
        "parse_ok": bool(gpus) and all(results),
        "passed": bool(gpus) and all(r == "OK" for r in results),
        "gpus": gpus,
        "total_errors": sum(g.get("errors", 0) for g in gpus),
        "gflops_steady_total": round(sum(g.get("gflops_steady_median", 0) for g in gpus), 1),
        "headline": {"name": "steady-state Gflop/s (sum of GPUs)",
                     "value": round(sum(g.get("gflops_steady_median", 0) for g in gpus), 1), "unit": "Gflop/s"},
    }


# ---------------------------------------------------------------------------
# nccl-tests
# ---------------------------------------------------------------------------
_NCCL_OP = re.compile(r"^### rhcos-gpu-bench op=(\w+)", re.M)
_NCCL_AVG = re.compile(r"#\s*Avg bus bandwidth\s*:\s*([\d.]+)")
_NCCL_OOB = re.compile(r"#\s*Out of bounds values\s*:\s*(\d+)\s*(\w+)")


def _num(tok: str):
    try:
        return float(tok)
    except ValueError:
        return None


# One "#  Rank  N Group ..." line per rank in the nccl-tests header.
_NCCL_RANK = re.compile(r"^#\s+Rank\s+\d+\s+Group", re.M)


def parse_nccl(stdout: str) -> dict:
    sections = []
    marks = list(_NCCL_OP.finditer(stdout))
    if marks:
        for i, m in enumerate(marks):
            end = marks[i + 1].start() if i + 1 < len(marks) else len(stdout)
            sections.append((m.group(1), stdout[m.end():end]))
    else:
        sections.append(("unknown", stdout))
    ops = {}
    for op, text in sections:
        rows = []
        for line in text.splitlines():
            # size count type redop root | time algbw busbw #wrong (out-of-place) | same (in-place)
            # [timestamp] [tuning columns]. With -c 0 the #wrong columns read "N/A".
            toks = line.split()
            if len(toks) < 13 or not toks[0].isdigit() or not toks[1].isdigit():
                continue
            row = {
                "size_bytes": int(toks[0]),
                "count": int(toks[1]),
                "type": toks[2],
                "redop": toks[3],
                "oop_time_us": _num(toks[5]), "oop_algbw_gbs": _num(toks[6]),
                "oop_busbw_gbs": _num(toks[7]), "oop_wrong": _num(toks[8]),
                "ip_time_us": _num(toks[9]), "ip_algbw_gbs": _num(toks[10]),
                "ip_busbw_gbs": _num(toks[11]), "ip_wrong": _num(toks[12]),
            }
            rows.append(row)
        avg = _NCCL_AVG.search(text)
        oob = _NCCL_OOB.search(text)
        wrong = sum(int(r[k] or 0) for r in rows for k in ("oop_wrong", "ip_wrong"))
        peak = max(rows, key=lambda r: r["oop_busbw_gbs"] or 0) if rows else None
        ops[op] = {
            "rows": rows,
            "avg_busbw_gbs": float(avg.group(1)) if avg else None,
            "peak_busbw_gbs": peak["oop_busbw_gbs"] if peak else None,
            "peak_algbw_gbs": max((r["oop_algbw_gbs"] or 0 for r in rows), default=None) if rows else None,
            "peak_at_bytes": peak["size_bytes"] if peak else None,
            "wrong_values": wrong,
            "out_of_bounds": int(oob.group(1)) if oob else None,
            "check": oob.group(2) if oob else None,
        }
    all_ok = bool(ops) and all(o["rows"] for o in ops.values())
    first = next(iter(ops.values()), {})
    op = next(iter(ops), "-")
    # nccl-tests prints one "#  Rank" line per GPU in each collective's header; count one header.
    ranks = len(_NCCL_RANK.findall(sections[0][1])) or None
    if ranks == 1:
        # Bus bandwidth is 0 by definition with one rank (no data crosses between GPUs); the
        # algorithm bandwidth still shows that NCCL ran on the GPU.
        headline = {"name": f"peak algorithm bandwidth ({op}, 1 GPU: no inter-GPU traffic)",
                    "value": first.get("peak_algbw_gbs"), "unit": "GB/s"}
    else:
        headline = {"name": f"peak bus bandwidth ({op})", "value": first.get("peak_busbw_gbs"), "unit": "GB/s"}
    return {
        "parse_ok": all_ok,
        "passed": all_ok and all(o["wrong_values"] == 0 and (o["out_of_bounds"] in (0, None)) for o in ops.values()),
        "ranks": ranks,
        "ops": ops,
        "headline": headline,
    }


# ---------------------------------------------------------------------------
# HPL / HPL-MxP (NVIDIA HPC Benchmarks)
# ---------------------------------------------------------------------------
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
# NVIDIA's xhpl prints "T/V  N  NB  P  Q  Time  Gflops (   per GPU)"; netlib HPL has no per-GPU column.
_HPL_ROW = re.compile(r"^(W[RC]\S*)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+([\d.]+)\s+([\d.]+e[+-]\d+|[\d.]+)"
                      r"(?:\s*\(\s*([\d.]+e[+-]\d+|[\d.]+)\s*\))?", re.M)
_HPL_RESID = re.compile(r"\|\|Ax-b\|\|.*?=\s*([\d.eE+-]+)\s*\.+\s*(PASSED|FAILED)")


def parse_hpl(stdout: str) -> dict:
    runs = [{"tv": m.group(1), "N": int(m.group(2)), "NB": int(m.group(3)), "P": int(m.group(4)),
             "Q": int(m.group(5)), "time_s": float(m.group(6)), "gflops": float(m.group(7)),
             "gflops_per_gpu": float(m.group(8)) if m.group(8) else None}
            for m in _HPL_ROW.finditer(_ANSI.sub("", stdout))]
    resid = [{"residual": float(m.group(1)), "status": m.group(2)} for m in _HPL_RESID.finditer(stdout)]
    best = max(runs, key=lambda r: r["gflops"]) if runs else None
    return {
        "parse_ok": bool(runs),
        "passed": bool(runs) and bool(resid) and all(r["status"] == "PASSED" for r in resid),
        "runs": runs,
        "residual_checks": resid,
        "headline": {"name": "HPL Gflop/s", "value": best["gflops"] if best else None, "unit": "Gflop/s"},
    }


# xhpl_mxp prints "GFLOPS = %8.4e, per GPU = %10.2f" for the full solve (LU + iterative
# refinement) and "LU GFLOPS = ..." for the low-precision factorization alone.
_MXP_TOTAL = re.compile(r"(?<!LU )GFLOPS = ([\d.]+e[+-]\d+), per GPU =\s*([\d.]+)")
_MXP_LU = re.compile(r"LU GFLOPS = ([\d.]+e[+-]\d+), per GPU =\s*([\d.]+)")


def parse_hpl_mxp(stdout: str) -> dict:
    text = _ANSI.sub("", stdout)
    total = [(float(a), float(b)) for a, b in _MXP_TOTAL.findall(text)]
    lu = [(float(a), float(b)) for a, b in _MXP_LU.findall(text)]
    verdicts = re.findall(r"\b(PASSED|FAILED)\b", text)
    gflops = total[-1][0] if total else None
    return {
        "parse_ok": gflops is not None,
        "passed": gflops is not None and bool(verdicts) and all(v == "PASSED" for v in verdicts),
        "gflops": gflops,
        "gflops_per_gpu": total[-1][1] if total else None,
        "lu_gflops": lu[-1][0] if lu else None,
        "verdicts": verdicts,
        "headline": {"name": "HPL-MxP Gflop/s (mixed precision, with refinement)", "value": gflops, "unit": "Gflop/s"},
    }


# ---------------------------------------------------------------------------
# Vdbench (file system workloads)
# ---------------------------------------------------------------------------
_VDB_START = re.compile(r"Starting RD=(\S+?);.*?(?:For loops:\s*(.*?))?(?:</b>|$)", re.M)
# avg line columns for file system workloads (Vdbench totals.html):
# ReqstdOps rate/resp, cpu% total/sys, read pct, read rate/resp, write rate/resp,
# mb/sec read/write/total, xfer size, ...
_VDB_COLS = ["ops_rate", "ops_resp_ms", "cpu_total", "cpu_sys", "read_pct", "read_rate", "read_resp_ms",
             "write_rate", "write_resp_ms", "mb_read", "mb_write", "mb_total", "xfer_size"]


def parse_vdbench(totals_html: str) -> dict:
    text = re.sub(r"<[^>]+>", "", totals_html)
    results = []
    current = None
    for line in text.splitlines():
        m = _VDB_START.search(line)
        if m:
            current = {"rd": m.group(1), "loops": (m.group(2) or "").strip()}
            continue
        if current and re.search(r"\bavg_\d+-\d+\b", line):
            toks = line.split()
            idx = next(i for i, t in enumerate(toks) if t.startswith("avg_"))
            nums = [_num(t) for t in toks[idx + 1: idx + 1 + len(_VDB_COLS)]]
            entry = dict(current)
            entry.update({k: v for k, v in zip(_VDB_COLS, nums)})
            if current["rd"] != "format":
                results.append(entry)
            current = None
    return {
        "parse_ok": bool(results),
        "passed": bool(results),
        "runs": results,
        "headline": {"name": "max MB/s (any workload)",
                     "value": max((r.get("mb_total") or 0 for r in results), default=None), "unit": "MB/s"},
    }


# ---------------------------------------------------------------------------
# DCGM diagnostics
# ---------------------------------------------------------------------------


def parse_dcgm(diag_json: str) -> dict:
    try:
        data = json.loads(diag_json)
    except ValueError:
        return {"parse_ok": False, "passed": False, "tests": []}
    tests = []

    def walk(node, category=""):
        if isinstance(node, dict):
            cat = node.get("category", category)
            name = node.get("name") or node.get("test_name")
            results = node.get("results")
            if name and isinstance(results, list):
                statuses = [str(r.get("status", "")).lower() for r in results if isinstance(r, dict)]
                warnings = [w for r in results if isinstance(r, dict)
                            for w in ([r.get("warnings")] if isinstance(r.get("warnings"), str) else r.get("warnings") or [])]
                tests.append({"category": cat, "name": name, "statuses": statuses,
                              "status": "fail" if "fail" in statuses else ("pass" if "pass" in statuses else
                                                                         (statuses[0] if statuses else "unknown")),
                              "warnings": [w if isinstance(w, str) else w.get("warning", json.dumps(w)) for w in warnings][:5]})
            elif name and "status" in node and not isinstance(node.get("status"), dict):
                tests.append({"category": cat, "name": name, "status": str(node["status"]).lower(), "warnings": []})
            for v in node.values():
                walk(v, cat)
        elif isinstance(node, list):
            for v in node:
                walk(v, category)

    walk(data)
    failed = [t for t in tests if t["status"] == "fail"]
    return {
        "parse_ok": bool(tests),
        "passed": bool(tests) and not failed,
        "tests": tests,
        "failed_tests": [t["name"] for t in failed],
        "headline": {"name": "diagnostic tests passed", "value": f"{len(tests) - len(failed)}/{len(tests)}", "unit": ""},
    }


# ---------------------------------------------------------------------------
# Telemetry and GPU health
# ---------------------------------------------------------------------------

EVENT_REASON_BITS = {
    0x1: "gpu_idle", 0x2: "applications_clocks_setting", 0x4: "sw_power_cap", 0x8: "hw_slowdown",
    0x10: "sync_boost", 0x20: "sw_thermal_slowdown", 0x40: "hw_thermal_slowdown",
    0x80: "hw_power_brake_slowdown", 0x100: "display_clock_setting",
}


HEADER_ALIASES = {"clocks.current.sm": "clocks.sm", "clocks.current.memory": "clocks.mem",
                  "clocks.current.graphics": "clocks.gr"}


_XID = re.compile(r"NVRM: Xid \(")


def summarize_telemetry(csv_text: str) -> dict:
    reader = csv.reader(io.StringIO(csv_text))
    header = None
    per_gpu: dict = {}
    for row in reader:
        if not row:
            continue
        if header is None:
            # nvidia-smi prints some columns under other names than the query field
            # (clocks.sm -> "clocks.current.sm [MHz]"); map them back to the query names.
            header = [HEADER_ALIASES.get(h.strip().split(" [")[0], h.strip().split(" [")[0]) for h in row]
            continue
        rec = dict(zip(header, (c.strip() for c in row)))
        idx = rec.get("index")
        if idx is None:
            continue
        g = per_gpu.setdefault(idx, {"samples": 0, "reasons": {}, "_vals": {}})
        g["samples"] += 1
        for key in ("utilization.gpu", "utilization.memory", "memory.used", "temperature.gpu",
                    "temperature.memory", "power.draw", "clocks.sm", "clocks.mem",
                    "ecc.errors.corrected.volatile.total", "ecc.errors.uncorrected.volatile.total"):
            v = _num(rec.get(key, "")) if rec.get(key) not in (None, "", "[N/A]", "N/A") else None
            if v is not None:
                g["_vals"].setdefault(key, []).append(v)
        for key in ("clocks_event_reasons.active", "clocks_throttle_reasons.active"):
            raw = rec.get(key, "")
            if raw.startswith("0x"):
                mask = int(raw, 16)
                for bit, name in EVENT_REASON_BITS.items():
                    if mask & bit and bit != 0x1:
                        g["reasons"][name] = g["reasons"].get(name, 0) + 1
                break
        g["name"] = rec.get("uuid", g.get("name"))
    out = {}
    for idx, g in per_gpu.items():
        vals = g.pop("_vals")
        stats = {}
        for key, series in vals.items():
            stats[key] = {"min": min(series), "max": max(series), "avg": round(sum(series) / len(series), 2)}
        out[idx] = {"uuid": g.get("name"), "samples": g["samples"], "stats": stats,
                    "clock_event_reason_samples": g["reasons"]}
    return {"gpus": out, "sampled": bool(out)}


def _xml_text(node, path):
    el = node.find(path)
    return el.text.strip() if el is not None and el.text else None


def smi_health(xml_text: str) -> dict:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return {}
    gpus = {}
    for gpu in root.findall("gpu"):
        uuid = _xml_text(gpu, "uuid")
        ecc = {}
        for scope in ("volatile", "aggregate"):
            for kind in ("single_bit", "double_bit"):
                tot = gpu.find(f"ecc_errors/{scope}/{kind}/total")
                if tot is not None and tot.text and tot.text.strip().isdigit():
                    ecc[f"{scope}_{kind}"] = int(tot.text.strip())
            for kind in ("sram_correctable", "sram_uncorrectable", "dram_correctable", "dram_uncorrectable"):
                v = _xml_text(gpu, f"ecc_errors/{scope}/{kind}")
                if v and v.isdigit():
                    ecc[f"{scope}_{kind}"] = int(v)
        gpus[uuid] = {
            "name": _xml_text(gpu, "product_name"),
            "ecc_mode": _xml_text(gpu, "ecc_mode/current_ecc"),
            "ecc": ecc,
            "retired_pages_pending": _xml_text(gpu, "retired_pages/pending_retirement"),
            "remapped_rows_pending": _xml_text(gpu, "remapped_rows/remapped_row_pending"),
            "remapped_rows_failure": _xml_text(gpu, "remapped_rows/remapped_row_failure_occurred"),
            "pcie_gen_max": _xml_text(gpu, "pci/pci_gpu_link_info/pcie_gen/max_link_gen"),
            "pcie_width_max": _xml_text(gpu, "pci/pci_gpu_link_info/link_widths/max_link_width"),
        }
    return {"driver_version": _xml_text(root, "driver_version"), "cuda_version": _xml_text(root, "cuda_version"),
            "gpus": gpus}


def health_delta(before: dict, after: dict) -> dict:
    out = {}
    for uuid, a in (after.get("gpus") or {}).items():
        b = (before.get("gpus") or {}).get(uuid, {})
        delta = {k: v - b.get("ecc", {}).get(k, 0) for k, v in a.get("ecc", {}).items()
                 if v - b.get("ecc", {}).get(k, 0)}
        out[uuid] = {"ecc_delta": delta, "remapped_rows_pending": a.get("remapped_rows_pending"),
                     "retired_pages_pending": a.get("retired_pages_pending")}
    return out


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


def parse_run(run_dir: str) -> dict:
    spec = json.loads(_read(os.path.join(run_dir, "run-spec.json")) or "{}")
    if not spec:
        raise UserError(f"{run_dir} has no run-spec.json")
    raw = os.path.join(run_dir, "raw")
    stdout = _read(os.path.join(raw, "stdout.log"))
    bench = spec["benchmark"]
    if bench == "gpu-burn":
        metrics = parse_gpu_burn(stdout)
    elif bench == "nccl":
        metrics = parse_nccl(stdout)
    elif bench == "hpl":
        metrics = parse_hpl(stdout)
    elif bench == "hpl-mxp":
        metrics = parse_hpl_mxp(stdout)
    elif bench == "vdbench":
        metrics = parse_vdbench(_read(os.path.join(raw, "vdbench-output", "totals.html")))
    elif bench == "dcgm":
        metrics = parse_dcgm(_read(os.path.join(raw, "dcgm-diag.json")))
    else:
        raise UserError(f"no parser for {bench}")
    metrics["result_class"] = spec.get("result_class")
    tele = _read(os.path.join(raw, "telemetry.csv"))
    metrics["telemetry"] = summarize_telemetry(tele) if tele else {"sampled": False}
    before = smi_health(_read(os.path.join(raw, "nvidia-smi-before.xml")))
    after = smi_health(_read(os.path.join(raw, "nvidia-smi-after.xml")))
    metrics["gpu_health"] = {"before": before, "after": after, "delta": health_delta(before, after) if after else {}}
    events_path = os.path.join(run_dir, "events.log")
    events = _read(events_path)
    # Only real driver reports count ("NVRM: Xid (PCI:0000:31:00): 79, ..."); events.log also carries
    # notes such as "kernel log not readable ...; Xid events were not collected".
    metrics["xid_events"] = [l for l in events.splitlines() if _XID.search(l)]
    # An empty events.log means the log was read and had nothing new.
    metrics["kernel_log_collected"] = os.path.isfile(events_path) and "kernel log not readable" not in events
    return metrics


def _cmd_parse(args) -> int:
    metrics = parse_run(args.run_dir)
    with open(os.path.join(args.run_dir, "metrics.json"), "w", encoding="utf-8") as fh:
        json.dump(metrics, fh, indent=2)
    h = metrics.get("headline") or {}
    print(f"{h.get('name', 'result')}: {h.get('value')} {h.get('unit', '')}".rstrip())
    print(f"parsed: {metrics.get('parse_ok')}, benchmark self-check passed: {metrics.get('passed')}")
    return 0


def register(sub) -> None:
    p = sub.add_parser("parse", help="parse a result directory into metrics.json")
    p.add_argument("run_dir")
    p.set_defaults(func=_cmd_parse)
