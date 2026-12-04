"""Reports (JSON, CSV, Markdown, standalone HTML) and cross-run comparison.

Input is one or more result directories (each with run.json, metrics.json and raw/). A report
never re-runs anything and never changes a run's status: "passed" means the benchmark ran to
completion and its own correctness check passed. Performance numbers are reported as measured,
with no "expected" or peak values, because those depend on SKU, clocks, power limits and cooling.
"""

from __future__ import annotations

import csv
import html
import io
import json
import os
import time

from . import parse
from .errors import UserError

STATUS_ORDER = ("passed", "failed", "timeout", "unparsed", "error")


def _load(path: str):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, ValueError):
        return None


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


def find_runs(paths: list) -> list:
    out = []
    for p in paths:
        if os.path.isfile(os.path.join(p, "run.json")):
            out.append(p)
        elif os.path.isdir(p):
            for name in sorted(os.listdir(p)):
                d = os.path.join(p, name)
                if os.path.isfile(os.path.join(d, "run.json")):
                    out.append(d)
    return out


def load_run(d: str) -> dict:
    run = _load(os.path.join(d, "run.json")) or {}
    metrics = _load(os.path.join(d, "metrics.json")) or {}
    gpus = run.get("gpus") or []
    smi = ((metrics.get("gpu_health") or {}).get("before") or {})
    used = (gpus[: run.get("gpu_count") or len(gpus)]) if gpus else []
    return {
        "dir": d,
        "run": run,
        "metrics": metrics,
        "gpu_model": used[0]["name"] if used else None,
        "driver": smi.get("driver_version"),
        "cuda": smi.get("cuda_version"),
    }


def _duration(run: dict):
    try:
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        a = time.mktime(time.strptime(run["started_at"], fmt))
        b = time.mktime(time.strptime(run["finished_at"], fmt))
        return int(b - a)
    except (KeyError, TypeError, ValueError):
        return None


def _throttle(metrics: dict) -> str:
    gpus = ((metrics.get("telemetry") or {}).get("gpus") or {})
    reasons: dict = {}
    for g in gpus.values():
        for k, v in (g.get("clock_event_reason_samples") or {}).items():
            reasons[k] = reasons.get(k, 0) + v
    return ", ".join(f"{k}({v})" for k, v in sorted(reasons.items(), key=lambda kv: -kv[1])) or "none"


def _tele_stat(metrics: dict, key: str, agg: str):
    vals = [g["stats"][key][agg] for g in ((metrics.get("telemetry") or {}).get("gpus") or {}).values()
            if key in (g.get("stats") or {})]
    if not vals:
        return None
    return round(max(vals) if agg == "max" else sum(vals) / len(vals), 1)


def rows(runs: list) -> list:
    out = []
    for r in runs:
        run, m = r["run"], r["metrics"]
        # metrics.json is the parser's latest word (re-parsing updates it); run.json keeps a copy.
        h = m.get("headline") or run.get("headline") or {}
        delta = (m.get("gpu_health") or {}).get("delta") or {}
        ecc_new = sum(sum(v.get("ecc_delta", {}).values()) for v in delta.values())
        out.append({
            "run_id": run.get("run_id"),
            "benchmark": run.get("benchmark"),
            "profile": run.get("profile"),
            "result_class": run.get("result_class"),
            "mode": run.get("mode"),
            "status": run.get("status"),
            "nodes": ",".join(run.get("nodes") or []),
            "gpu_model": r.get("gpu_model"),
            "gpu_count": run.get("gpu_count"),
            "driver": r.get("driver"),
            "cuda": r.get("cuda"),
            "ocp_version": (run.get("cluster") or {}).get("version"),
            "metric": h.get("name"),
            "value": h.get("value"),
            "unit": h.get("unit"),
            "duration_s": _duration(run),
            "max_temp_c": _tele_stat(m, "temperature.gpu", "max"),
            "avg_power_w": _tele_stat(m, "power.draw", "avg"),
            "avg_sm_clock_mhz": _tele_stat(m, "clocks.sm", "avg"),
            "clock_event_reasons": _throttle(m),
            # "n/a" when the kernel log could not be read: zero would claim a clean run.
            "xid_events": len(m.get("xid_events") or []) if m.get("kernel_log_collected", True) else "n/a",
            # Which checks failed (DCGM tests), so a failed run says why without opening it.
            "failed_checks": ", ".join(t.get("name", "?") for t in m.get("tests") or [] if t.get("status") == "fail"),
            "new_ecc_errors": ecc_new,
            "image_digest": run.get("image_digest"),
            "security_deviations": "; ".join(run.get("security_deviations") or []),
            "started_at": run.get("started_at"),
        })
    return out


# ---------------------------------------------------------------------------
# Output formats
# ---------------------------------------------------------------------------


def to_csv(table: list) -> str:
    if not table:
        return ""
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(table[0].keys()))
    w.writeheader()
    w.writerows(table)
    return buf.getvalue()


def _fmt(v, digits=None) -> str:
    """Numbers for people: thousands separators, no padded zeros ("56", "52.4", "11,472")."""
    if v is None:
        return "-"
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return str(v)
    if digits is None:
        digits = 0 if abs(v) >= 1000 else 2
    text = f"{v:,.{digits}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def to_markdown(table: list, title: str) -> str:
    out = [f"# {title}", ""]
    counts = {s: sum(1 for r in table if r["status"] == s) for s in STATUS_ORDER}
    out.append("Status: " + ", ".join(f"{k} {v}" for k, v in counts.items() if v) + ".")
    out.append("")
    out.append("`passed` means the benchmark completed and its own correctness check passed.")
    out.append("Numbers are as measured on this system; no expected or peak values are implied.")
    out.append("")
    out.append("| Benchmark | Profile | Mode | Node(s) | GPU | Status | Result | Max temp | Avg power | Clock events | Xid |")
    out.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for r in table:
        gpu = f"{r['gpu_count']}x {r['gpu_model']}" if r.get("gpu_model") else "-"
        res = f"{_fmt(r['value'])} {r['unit'] or ''}".strip() if r["value"] is not None else "-"
        if r.get("failed_checks"):
            res += f" (failed: {r['failed_checks']})"
        out.append(f"| {r['benchmark']} | {r['profile']} | {r['mode']} | {r['nodes']} | {gpu} | {r['status']} | "
                   f"{res} | {_fmt(r['max_temp_c'], 0)} | {_fmt(r['avg_power_w'], 1)} | {r['clock_event_reasons']} | {r['xid_events']} |")
    out.append("")
    devs = [r for r in table if r["security_deviations"]]
    if devs:
        out += ["## Security deviations", ""]
        out += [f"- {r['run_id']}: {r['security_deviations']}" for r in devs]
        out.append("")
    return "\n".join(out)


_CSS = """
body{font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;margin:0;color:#1d2433;background:#f6f7f9}
main{max-width:1200px;margin:0 auto;padding:32px 24px}
h1{font-size:22px;margin:0 0 4px} h2{font-size:17px;margin:32px 0 8px} h3{font-size:15px;margin:20px 0 6px}
.sub{color:#5b6477;margin:0 0 24px}
.cards{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}
.card{background:#fff;border:1px solid #e1e4ea;border-radius:8px;padding:12px 16px;min-width:120px}
.card b{display:block;font-size:22px}
table{border-collapse:collapse;width:100%;background:#fff;border:1px solid #e1e4ea;border-radius:8px;overflow:hidden}
.scroll{overflow-x:auto}
th,td{white-space:nowrap;padding:7px 10px;border-bottom:1px solid #eef0f3;text-align:left;vertical-align:top;font-variant-numeric:tabular-nums}
th{background:#f0f2f5;font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.03em;color:#4a5263}
td.num{text-align:right}
.why{display:block;color:#9b1c1c;font-size:12px}
.s{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;font-weight:600}
.s-passed{background:#e3f4e8;color:#17663a}.s-failed,.s-error{background:#fde8e8;color:#9b1c1c}
.s-timeout,.s-unparsed{background:#fff4dc;color:#8a5a00}
.run{background:#fff;border:1px solid #e1e4ea;border-radius:8px;padding:12px 16px;margin:12px 0}
.run dl{display:grid;grid-template-columns:160px 1fr;gap:2px 12px;margin:8px 0}
.run dt{color:#5b6477}.run dd{margin:0;word-break:break-all}
code{font:12px ui-monospace,SFMono-Regular,Menlo,monospace;background:#f0f2f5;padding:1px 4px;border-radius:4px}
svg text{font:11px -apple-system,sans-serif;fill:#5b6477}
.note{color:#5b6477;font-size:13px}
"""


def _sparkline(series: list, label: str, unit: str) -> str:
    if len(series) < 2:
        return ""
    w, h, pad = 360, 56, 4
    lo, hi = min(series), max(series)
    span = (hi - lo) or 1.0
    step = (w - 2 * pad) / (len(series) - 1)
    pts = " ".join(f"{pad + i * step:.1f},{h - pad - (v - lo) / span * (h - 2 * pad):.1f}" for i, v in enumerate(series))
    return (f'<figure style="margin:4px 0"><svg width="{w}" height="{h + 14}" role="img" aria-label="{html.escape(label)}">'
            f'<polyline fill="none" stroke="#3563c9" stroke-width="1.5" points="{pts}"/>'
            f'<text x="0" y="{h + 12}">{html.escape(label)}: {lo:g} to {hi:g} {html.escape(unit)}</text></svg></figure>')


def _telemetry_series(run_dir: str, key: str) -> list:
    text = _read(os.path.join(run_dir, "raw", "telemetry.csv"))
    if not text:
        return []
    reader = csv.reader(io.StringIO(text))
    header = None
    by_ts: dict = {}
    for row in reader:
        if not row:
            continue
        if header is None:
            header = [parse.HEADER_ALIASES.get(c.strip().split(" [")[0], c.strip().split(" [")[0]) for c in row]
            continue
        rec = dict(zip(header, (c.strip() for c in row)))
        try:
            v = float(rec.get(key, ""))
        except ValueError:
            continue
        ts = rec.get("timestamp", str(len(by_ts)))
        by_ts.setdefault(ts, []).append(v)
    # One point per sample time: the sum across GPUs for power, the max for temperature/clocks.
    agg = sum if key == "power.draw" else max
    series = [agg(v) for v in by_ts.values()]
    if len(series) > 300:
        stride = len(series) // 300 + 1
        series = series[::stride]
    return series


def _short_nodes(nodes: str) -> str:
    """ip-10-0-20-170.ec2.internal -> ip-10-0-20-170; the full name stays in the cell's title."""
    return ",".join(n.split(".", 1)[0] for n in (nodes or "").split(","))


def _bar_chart(table: list) -> str:
    groups: dict = {}
    for r in table:
        if isinstance(r["value"], (int, float)) and r["status"] in ("passed", "failed"):
            # Same grouping as compare: only runs of the same test are put side by side.
            key = (r["benchmark"], r["result_class"], r["profile"], r["gpu_count"], r["metric"], r["unit"])
            groups.setdefault(key, []).append(r)
    out = []
    for (bench, _rc, profile, _n, metric, unit), rs in groups.items():
        if len(rs) < 2:
            continue
        mx = max(r["value"] for r in rs) or 1
        bw, gap, w = 22, 10, 520
        h = len(rs) * (bw + gap) + 10
        bars = []
        for i, r in enumerate(rs):
            y = i * (bw + gap) + 5
            ln = (w - 260) * r["value"] / mx
            node = _short_nodes(r["nodes"])
            when = (r.get("started_at") or "")[5:16].replace("T", " ")
            lab = html.escape(f"{r['mode']} · {node} · {when}")
            bars.append(f'<text x="0" y="{y + 15}">{lab[:44]}</text>'
                        f'<rect x="250" y="{y}" width="{ln:.1f}" height="{bw}" rx="3" fill="#3563c9"/>'
                        f'<text x="{256 + ln:.1f}" y="{y + 15}">{_fmt(r["value"])}</text>')
        out.append(f"<h3>{html.escape(bench)} / {html.escape(str(profile))}: {html.escape(metric or '')} ({html.escape(unit or '')})</h3>"
                   f'<svg width="{w + 80}" height="{h}" role="img">{"".join(bars)}</svg>')
    return "".join(out)


def to_html(table: list, runs: list, title: str) -> str:
    e = html.escape
    counts = {s: sum(1 for r in table if r["status"] == s) for s in STATUS_ORDER}
    cards = "".join(f'<div class="card"><span class="s s-{k}">{k}</span><b>{v}</b></div>' for k, v in counts.items() if v)
    head = ("<tr><th>Benchmark</th><th>Profile</th><th>Mode</th><th>Node(s)</th><th>GPU</th><th>Status</th>"
            "<th>Result</th><th>Max °C</th><th>Avg W</th><th>Avg SM MHz</th><th>Clock events</th><th>Xid</th></tr>")
    body = []
    for r in table:
        gpu = f"{r['gpu_count']}x {r['gpu_model']}" if r.get("gpu_model") else "-"
        res = f"{_fmt(r['value'])} {r['unit'] or ''}" if r["value"] is not None else "-"
        why = f"<span class='why'>failed: {e(r['failed_checks'])}</span>" if r.get("failed_checks") else ""
        body.append(f"<tr><td>{e(str(r['benchmark']))}</td><td>{e(str(r['profile']))}</td><td>{e(str(r['mode']))}</td>"
                    f"<td title='{e(r['nodes'])}'>{e(_short_nodes(r['nodes']))}</td><td>{e(gpu)}</td><td><span class='s s-{e(str(r['status']))}'>{e(str(r['status']))}</span></td>"
                    f"<td class='num'>{e(res)}{why}</td><td class='num'>{_fmt(r['max_temp_c'], 0)}</td>"
                    f"<td class='num'>{_fmt(r['avg_power_w'], 1)}</td><td class='num'>{_fmt(r['avg_sm_clock_mhz'], 0)}</td><td>{e(r['clock_event_reasons'])}</td>"
                    f"<td class='num'>{r['xid_events']}</td></tr>")
    details = []
    for r, row in zip(runs, table):
        run = r["run"]
        cluster = run.get("cluster") or {}
        host = run.get("host") or {}
        spark = (_sparkline(_telemetry_series(r["dir"], "power.draw"), "power (sum of GPUs)", "W")
                 + _sparkline(_telemetry_series(r["dir"], "temperature.gpu"), "temperature (hottest GPU)", "°C")
                 + _sparkline(_telemetry_series(r["dir"], "clocks.sm"), "SM clock (highest GPU)", "MHz"))
        fields = [
            ("Run ID", run.get("run_id")), ("Status", run.get("status")), ("Exit code", run.get("exit_code")),
            ("Result class", run.get("result_class")), ("Mode", run.get("mode_label")),
            ("Server", f"{host.get('hostname')}: {host.get('os')}, kernel {host.get('kernel')} (no OpenShift)") if host
            else ("Cluster", f"{cluster.get('api')} (OpenShift {cluster.get('version')})"),
            ("Driver / CUDA", f"{row['driver']} / {row['cuda']}"),
            ("Image", run.get("image")), ("Image digest", run.get("image_digest") or "-"),
            ("Command", run.get("command")), ("Started", run.get("started_at")),
            ("Duration", f"{row['duration_s']} s" if row["duration_s"] is not None else "-"),
            ("Security", f"{run.get('security')} (admitted SCC: {run.get('admitted_scc')})" if run.get("admitted_scc")
             else run.get("security")), ("Deviations", row["security_deviations"] or "none"),
            ("Notes", "; ".join(run.get("notes") or []) or "none"), ("Toolkit", run.get("toolkit_version")),
        ]
        dl = "".join(f"<dt>{e(k)}</dt><dd>{'<code>' + e(str(v)) + '</code>' if k in ('Command', 'Image', 'Image digest') else e(str(v))}</dd>"
                     for k, v in fields)
        details.append(f'<div class="run"><h3>{e(str(run.get("benchmark")))} / {e(str(run.get("profile")))} / '
                       f'{e(str(run.get("mode")))}</h3><dl>{dl}</dl>{spark}</div>')
    return (f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
            f"<title>{e(title)}</title><style>{_CSS}</style></head><body><main>"
            f"<h1>{e(title)}</h1><p class='sub'>Generated {e(time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime()))} "
            f"from {len(table)} run(s).</p><div class='cards'>{cards}</div>"
            f"<p class='note'><b>passed</b> means the benchmark completed and its own correctness check passed. "
            f"Numbers are as measured on this system; no expected or peak values are implied.</p>"
            f"<h2>Runs</h2><div class=scroll><table>{head}{''.join(body)}</table></div>"
            f"<h2>Comparison</h2>{_bar_chart(table) or '<p class=note>Nothing to compare (needs two or more runs of the same benchmark, profile and GPU count).</p>'}"
            f"<h2>Run details</h2>{''.join(details)}</main></body></html>\n")


# ---------------------------------------------------------------------------
# Compare
# ---------------------------------------------------------------------------

def compare(table: list, baseline_mode: str = "job") -> list:
    """Group equivalent runs (same benchmark, result class, profile and GPU count) and express each
    against a baseline. The result class keeps native and emulated FP64 HPL apart even when an
    override turned emulation on in the plain hpl profile.

    The baseline is the Mode C run when the group has one, otherwise the first run. Groups mixing
    GPU models are still shown (comparing generations is a use case) but flagged.
    """
    groups: dict = {}
    for r in table:
        groups.setdefault((r["benchmark"], r.get("result_class"), r["profile"], r["gpu_count"]), []).append(r)
    out = []
    for rs in groups.values():
        base = next((r for r in rs if r["mode"] == baseline_mode and isinstance(r["value"], (int, float))), None) \
            or next((r for r in rs if isinstance(r["value"], (int, float))), None)
        models = {r["gpu_model"] for r in rs}
        for r in rs:
            rel = None
            if base and isinstance(r["value"], (int, float)) and base["value"]:
                rel = round(100.0 * (r["value"] - base["value"]) / base["value"], 2)
            out.append({**{k: r.get(k) for k in ("benchmark", "result_class", "profile", "gpu_count", "mode", "nodes",
                                                 "gpu_model", "status", "metric", "value", "unit", "run_id")},
                        "baseline_run": base["run_id"] if base else None,
                        "delta_pct": rel,
                        "mixed_gpu_models": len(models) > 1})
    return out


def compare_markdown(cmp: list) -> str:
    out = ["# Comparison", "", "Delta is relative to the Mode C (OpenShift Job) run of the same benchmark, result class, profile and GPU count,",
           "or to the first run when there is none. Single runs carry run-to-run variance; repeat runs before drawing conclusions.", "",
           "| Benchmark | Result class | Profile | GPUs | Mode | Node(s) | GPU model | Status | Result | Delta |",
           "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for r in cmp:
        delta = "baseline" if r["run_id"] == r["baseline_run"] else (f"{r['delta_pct']:+.2f}%" if r["delta_pct"] is not None else "-")
        res = f"{_fmt(r['value'])} {r['unit'] or ''}".strip() if r["value"] is not None else "-"
        if r.get("failed_checks"):
            res += f" (failed: {r['failed_checks']})"
        out.append(f"| {r['benchmark']} | {r['result_class'] or '-'} | {r['profile']} | {r['gpu_count']} | {r['mode']} | {r['nodes']} | "
                   f"{r['gpu_model']}{' (mixed)' if r['mixed_gpu_models'] else ''} | {r['status']} | {res} | {delta} |")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _cmd_report(args) -> int:
    dirs = find_runs(args.paths)
    if not dirs:
        raise UserError("no result directories with run.json found")
    runs = [load_run(d) for d in dirs]
    table = rows(runs)
    os.makedirs(args.out, exist_ok=True)
    title = args.title or "rhcos-gpu-bench report"
    with open(os.path.join(args.out, "report.json"), "w", encoding="utf-8") as fh:
        json.dump({"schema": "rhcos-gpu-bench/report/v1", "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                   "runs": table, "comparison": compare(table)}, fh, indent=2)
    with open(os.path.join(args.out, "report.csv"), "w", encoding="utf-8", newline="") as fh:
        fh.write(to_csv(table))
    with open(os.path.join(args.out, "report.md"), "w", encoding="utf-8") as fh:
        fh.write(to_markdown(table, title) + "\n" + compare_markdown(compare(table)))
    with open(os.path.join(args.out, "report.html"), "w", encoding="utf-8") as fh:
        fh.write(to_html(table, runs, title))
    print(f"{len(table)} run(s) -> {args.out}/report.{{json,csv,md,html}}")
    return 0


def _cmd_compare(args) -> int:
    dirs = find_runs(args.paths)
    if len(dirs) < 2:
        raise UserError("compare needs at least two result directories")
    cmp = compare(rows([load_run(d) for d in dirs]), args.baseline_mode)
    if args.format == "json":
        print(json.dumps(cmp, indent=2))
    else:
        print(compare_markdown(cmp))
    return 0


def register(sub) -> None:
    p = sub.add_parser("report", help="build reports from result directories")
    p.add_argument("paths", nargs="+")
    p.add_argument("--out", required=True)
    p.add_argument("--title")
    p.set_defaults(func=_cmd_report)
    p = sub.add_parser("compare", help="compare equivalent runs")
    p.add_argument("paths", nargs="+")
    p.add_argument("--baseline-mode", default="job")
    p.add_argument("--format", choices=("md", "json"), default="md")
    p.set_defaults(func=_cmd_compare)

