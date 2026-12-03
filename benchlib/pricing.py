"""AWS on-demand prices from the AWS Price List API, and the cost plan for a lab cluster.

Prices are looked up live (and cached for a week under .cache/pricing/) instead of being
typed into a table. A typed table is right on the day it is written and silently wrong for
every other region and every later month.

There is deliberately no fallback table: if the Price List API cannot be reached, `aws plan`
fails, because an approval based on a guessed price is not an informed approval.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time

from . import profiles
from .errors import UserError

HOURS_PER_MONTH = 730
CACHE_TTL = 7 * 24 * 3600
# The Price List API is only served from a few regions; us-east-1 answers for all regions.
PRICING_ENDPOINT_REGION = "us-east-1"
BOOTSTRAP_TYPE = "m6i.xlarge"
BOOTSTRAP_HOURS = 0.75


def _cache_dir() -> str:
    root = os.environ.get("BENCH_ROOT", os.getcwd())
    return os.path.join(root, ".cache", "pricing")


def _aws_get_products(service: str, filters: dict) -> list:
    cmd = [
        "aws", "pricing", "get-products",
        "--region", PRICING_ENDPOINT_REGION,
        "--service-code", service,
        "--output", "json",
        "--filters",
    ]
    cmd += [f"Type=TERM_MATCH,Field={k},Value={v}" for k, v in filters.items()]
    try:
        out = subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=120).stdout
    except FileNotFoundError as exc:
        raise UserError("aws CLI not found") from exc
    except subprocess.CalledProcessError as exc:
        raise UserError(f"AWS Price List API call failed: {exc.stderr.strip()[:300]}") from exc
    return [json.loads(item) for item in json.loads(out).get("PriceList", [])]


def _on_demand_dimensions(product: dict):
    for term in (product.get("terms") or {}).get("OnDemand", {}).values():
        for dim in term.get("priceDimensions", {}).values():
            yield dim


def _cached(key: str, fetch):
    path = os.path.join(_cache_dir(), re.sub(r"[^A-Za-z0-9_.-]", "_", key) + ".json")
    if os.path.isfile(path) and time.time() - os.path.getmtime(path) < CACHE_TTL:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    value = fetch()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(value, fh, indent=2)
    return value


def _pick(products: list, usage_pattern: str, unit: str, description_pattern: str = "") -> dict:
    usage_re = re.compile(usage_pattern)
    desc_re = re.compile(description_pattern) if description_pattern else None
    for product in products:
        usage = product["product"]["attributes"].get("usagetype", "")
        if not usage_re.search(usage):
            continue
        for dim in _on_demand_dimensions(product):
            if dim.get("unit") != unit:
                continue
            if desc_re and not desc_re.search(dim.get("description", "")):
                continue
            usd = float(dim["pricePerUnit"]["USD"])
            if usd > 0:
                return {
                    "usd": usd,
                    "unit": unit,
                    "usagetype": usage,
                    "description": dim.get("description", ""),
                    "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "source": "AWS Price List API (on-demand)",
                }
    raise UserError(f"no on-demand price matched usagetype~/{usage_pattern}/ unit={unit}")


def instance_hourly(region: str, instance_type: str) -> dict:
    def fetch():
        products = _aws_get_products(
            "AmazonEC2",
            {
                "instanceType": instance_type,
                "regionCode": region,
                "operatingSystem": "Linux",
                "tenancy": "Shared",
                "preInstalledSw": "NA",
                "capacitystatus": "Used",
            },
        )
        if not products:
            raise UserError(f"{instance_type} has no on-demand Linux price in {region}")
        return _pick(products, r"BoxUsage:", "Hrs")

    return _cached(f"{region}-ec2-{instance_type}", fetch)


def nat_hourly(region: str) -> dict:
    return _cached(
        f"{region}-nat-hour",
        lambda: _pick(
            _aws_get_products("AmazonEC2", {"productFamily": "NAT Gateway", "regionCode": region}),
            r"(^|-)NatGateway-Hours$",
            "Hrs",
        ),
    )


def nlb_hourly(region: str) -> dict:
    return _cached(
        f"{region}-nlb-hour",
        lambda: _pick(
            _aws_get_products("AWSELB", {"productFamily": "Load Balancer-Network", "regionCode": region}),
            r"^(?:[A-Z0-9]+-)?LoadBalancerUsage$",
            "Hrs",
            r"Network LoadBalancer-hour",
        ),
    )


def clb_hourly(region: str) -> dict:
    return _cached(
        f"{region}-clb-hour",
        lambda: _pick(
            _aws_get_products("AWSELB", {"productFamily": "Load Balancer", "regionCode": region}),
            r"^(?:[A-Z0-9]+-)?LoadBalancerUsage$",
            "Hrs",
        ),
    )


def ipv4_hourly(region: str) -> dict:
    return _cached(
        f"{region}-ipv4-hour",
        lambda: _pick(
            _aws_get_products("AmazonVPC", {"regionCode": region}),
            r"PublicIPv4:InUseAddress$",
            "Hrs",
        ),
    )


def gp3_gb_month(region: str) -> dict:
    return _cached(
        f"{region}-gp3-gbmonth",
        lambda: _pick(
            _aws_get_products(
                "AmazonEC2", {"productFamily": "Storage", "regionCode": region, "volumeApiName": "gp3"}
            ),
            r"EBS:VolumeUsage\.gp3$",
            "GB-Mo",
        ),
    )


def build_plan(region: str, cluster: dict, gpu_type: str, gpu_count: int, gpu_volume_gb: int,
               hours: float, include_cluster: bool = True) -> dict:
    """Line items with hourly cost. Every number carries the price record it came from."""
    items = []

    def add(component, qty, price, per_hour_factor=1.0, detail=""):
        unit_hourly = price["usd"] * per_hour_factor
        items.append({
            "component": component,
            "detail": detail,
            "quantity": qty,
            "unit_hourly_usd": round(unit_hourly, 6),
            "hourly_usd": round(unit_hourly * qty, 6),
            "price_source": price["source"],
            "price_usagetype": price["usagetype"],
            "price_fetched_at": price["fetched_at"],
        })

    root_gb = int(cluster.get("ROOT_GB", 120))
    if include_cluster:
        cc, wc = int(cluster["CONTROL_COUNT"]), int(cluster["WORKER_COUNT"])
        add("control plane nodes", cc, instance_hourly(region, cluster["CONTROL_TYPE"]),
            detail=cluster["CONTROL_TYPE"])
        if wc:
            add("worker nodes", wc, instance_hourly(region, cluster["WORKER_TYPE"]),
                detail=cluster["WORKER_TYPE"])
        add("EBS gp3 root volumes (GB)", (cc + wc) * root_gb, gp3_gb_month(region),
            per_hour_factor=1 / HOURS_PER_MONTH, detail=f"{cc + wc} x {root_gb} GB")
        add("NAT gateway", int(cluster.get("NAT_COUNT", 1)), nat_hourly(region),
            detail="plus $/GB data processed (not estimated)")
        add("Network load balancers", int(cluster.get("NLB_COUNT", 2)), nlb_hourly(region),
            detail="API external + internal")
        add("Classic load balancer", int(cluster.get("CLB_COUNT", 1)), clb_hourly(region),
            detail="default ingress")
        add("Public IPv4 addresses", int(cluster.get("PUBLIC_IPV4_COUNT", 3)), ipv4_hourly(region),
            detail="approximate count")
    if gpu_count:
        add("GPU worker nodes", gpu_count, instance_hourly(region, gpu_type), detail=gpu_type)
        add("EBS gp3 GPU node volumes (GB)", gpu_count * gpu_volume_gb, gp3_gb_month(region),
            per_hour_factor=1 / HOURS_PER_MONTH, detail=f"{gpu_count} x {gpu_volume_gb} GB")

    hourly = sum(i["hourly_usd"] for i in items)
    one_time = []
    if include_cluster:
        boot = instance_hourly(region, BOOTSTRAP_TYPE)
        one_time.append({
            "component": "bootstrap node during install",
            "detail": f"{BOOTSTRAP_TYPE} for about {BOOTSTRAP_HOURS} h",
            "usd": round(boot["usd"] * BOOTSTRAP_HOURS, 4),
        })
    total = hourly * hours + sum(o["usd"] for o in one_time)
    return {
        "region": region,
        "items": items,
        "one_time": one_time,
        "hourly_usd": round(hourly, 4),
        "planned_hours": hours,
        "planned_total_usd": round(total, 2),
        "not_included": [
            "NAT gateway and inter-AZ / internet data transfer (per GB)",
            "S3 bootstrap and image-registry buckets (small)",
            "Route 53 private hosted zone ($0.50/month, free if deleted within 12 h)",
            "Red Hat OpenShift subscription (separate from AWS billing)",
            "Taxes and support plans",
        ],
    }


def format_plan(plan: dict) -> str:
    lines = [f"{'component':34} {'detail':34} {'qty':>6} {'$/h each':>10} {'$/h':>9}"]
    for i in plan["items"]:
        lines.append(
            f"{i['component']:34} {i['detail'][:34]:34} {i['quantity']:>6} "
            f"{i['unit_hourly_usd']:>10.4f} {i['hourly_usd']:>9.4f}"
        )
    lines.append(f"{'total per hour':86} {plan['hourly_usd']:>9.4f}")
    for o in plan["one_time"]:
        lines.append(f"one-time: {o['component']} ({o['detail']}): ${o['usd']:.2f}")
    lines.append(
        f"planned: {plan['planned_hours']} h -> about ${plan['planned_total_usd']:.2f} "
        f"(prices: AWS Price List API, region {plan['region']})"
    )
    lines.append("not included: " + "; ".join(plan["not_included"]))
    return "\n".join(lines)


def _cmd_plan(args) -> int:
    cluster = profiles.load(args.cluster_profile) if args.cluster_profile else {}
    plan = build_plan(
        args.region, cluster, args.gpu_type, args.gpu_count, args.gpu_volume, args.hours,
        include_cluster=bool(args.cluster_profile),
    )
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(plan, fh, indent=2)
    print(format_plan(plan))
    return 0


def _cmd_price(args) -> int:
    print(f"{instance_hourly(args.region, args.instance_type)['usd']:.4f}")
    return 0


def register(sub) -> None:
    p = sub.add_parser("cost-plan", help="hourly cost plan for a lab cluster / GPU nodes")
    p.add_argument("--region", required=True)
    p.add_argument("--cluster-profile", help="profiles/aws/<name>.env (omit for GPU nodes only)")
    p.add_argument("--gpu-type", default="")
    p.add_argument("--gpu-count", type=int, default=0)
    p.add_argument("--gpu-volume", type=int, default=150)
    p.add_argument("--hours", type=float, default=4)
    p.add_argument("--json-out")
    p.set_defaults(func=_cmd_plan)

    p = sub.add_parser("instance-price", help="on-demand $/h for one instance type")
    p.add_argument("--region", required=True)
    p.add_argument("instance_type")
    p.set_defaults(func=_cmd_price)

    register_ledger(sub)


# ---------------------------------------------------------------------------
# Cost ledger
# ---------------------------------------------------------------------------
# Each line: {"ts": epoch, "event": str, "hourly_usd": total rate from this moment on, "note": str}.
# Spend is the integral of that step function. This is what makes GPU hours count even when
# the GPU node is gone by the time somebody asks what the session cost.


def ledger_add(path: str, event: str, hourly: float, note: str = "", ts: float | None = None) -> None:
    entry = {"ts": ts if ts is not None else time.time(), "event": event,
             "hourly_usd": round(float(hourly), 6), "note": note}
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def ledger_summary(path: str, now: float | None = None) -> dict:
    now = now if now is not None else time.time()
    entries = []
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            entries = [json.loads(line) for line in fh if line.strip()]
    entries.sort(key=lambda e: e["ts"])
    spent = 0.0
    for cur, nxt in zip(entries, entries[1:] + [None]):
        end = nxt["ts"] if nxt else now
        spent += cur["hourly_usd"] * max(0.0, end - cur["ts"]) / 3600
    current = entries[-1]["hourly_usd"] if entries else 0.0
    return {
        "entries": entries,
        "estimated_spend_usd": round(spent, 2),
        "current_hourly_usd": current,
        "first_event_at": entries[0]["ts"] if entries else None,
    }


def _cmd_ledger_add(args) -> int:
    ledger_add(args.file, args.event, args.hourly, args.note or "")
    return 0


def _cmd_ledger_summary(args) -> int:
    s = ledger_summary(args.file)
    if args.json:
        print(json.dumps(s, indent=2))
        return 0
    for e in s["entries"]:
        when = time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(e["ts"]))
        print(f"  {when}  {e['event']:<16} -> ${e['hourly_usd']:.4f}/h  {e['note']}")
    print(f"  current rate ${s['current_hourly_usd']:.4f}/h, estimated spend so far ${s['estimated_spend_usd']:.2f}")
    return 0


def register_ledger(sub) -> None:
    p = sub.add_parser("ledger-add")
    p.add_argument("--file", required=True)
    p.add_argument("--event", required=True)
    p.add_argument("--hourly", type=float, required=True)
    p.add_argument("--note", default="")
    p.set_defaults(func=_cmd_ledger_add)
    p = sub.add_parser("ledger-summary")
    p.add_argument("--file", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_ledger_summary)
