"""Read-only AWS scans: per-cluster leftovers (verify-clean) and region-wide billables (sweep).

verify-clean answers "did this cluster's teardown finish?" and matches by the installer's
cluster tag (kubernetes.io/cluster/<infraID>) plus the names this tool creates.
sweep answers "what in this account and region is still costing money?" and trusts no tags,
because the dangerous leftovers are exactly the ones whose infraID was lost.

Both only describe/list. Neither deletes anything.
"""

from __future__ import annotations

import json
import re
import subprocess

from . import pricing
from .errors import UserError

HOURS_PER_MONTH = 730


def aws(region: str | None, *args: str):
    cmd = ["aws"] + (["--region", region] if region else []) + list(args) + ["--output", "json"]
    try:
        res = subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=180)
    except subprocess.CalledProcessError as exc:
        raise UserError(f"{' '.join(cmd[:4])} failed: {exc.stderr.strip()[:300]}") from exc
    return json.loads(res.stdout or "null")


def _tags(obj: dict) -> dict:
    return {t["Key"]: t.get("Value", "") for t in obj.get("Tags") or obj.get("TagList") or []}


class Report:
    def __init__(self) -> None:
        self.findings: list = []
        self.hourly = 0.0
        self.unpriced: set = set()

    def add(self, kind: str, ident: str, detail: str = "", hourly: float = 0.0) -> None:
        self.findings.append({"kind": kind, "id": ident, "detail": detail, "hourly_usd": round(hourly, 4)})
        self.hourly += hourly

    def print(self, title: str) -> None:
        print(f"\n== {title}")
        if not self.findings:
            print("  OK    nothing found")
            return
        width = max(len(f["kind"]) for f in self.findings)
        for f in self.findings:
            cost = f"${f['hourly_usd']:.4f}/h" if f["hourly_usd"] else ""
            print(f"  {f['kind']:<{width}}  {f['id']:<28} {cost:>12}  {f['detail']}")
        print(f"  approx. ${self.hourly:.4f}/h (${self.hourly * 24:.2f}/day) on what is priced above")
        if self.unpriced:
            print(f"  no price lookup for: {', '.join(sorted(self.unpriced))}")


def _instance_price(region: str, itype: str, report: Report) -> float:
    try:
        return pricing.instance_hourly(region, itype)["usd"]
    except UserError:
        report.unpriced.add(itype)
        return 0.0


def _safe(fn, *args):
    try:
        return fn(*args)
    except UserError:
        return None


def sweep_region(region: str) -> Report:
    r = Report()
    nat_price = (_safe(pricing.nat_hourly, region) or {}).get("usd", 0.0)
    nlb_price = (_safe(pricing.nlb_hourly, region) or {}).get("usd", 0.0)
    clb_price = (_safe(pricing.clb_hourly, region) or {}).get("usd", 0.0)
    ip_price = (_safe(pricing.ipv4_hourly, region) or {}).get("usd", 0.0)
    gp3 = (_safe(pricing.gp3_gb_month, region) or {}).get("usd", 0.08)

    data = aws(region, "ec2", "describe-instances", "--filters",
               "Name=instance-state-name,Values=pending,running,stopping,stopped")
    for res in data.get("Reservations", []):
        for inst in res.get("Instances", []):
            state = inst["State"]["Name"]
            itype = inst["InstanceType"]
            name = _tags(inst).get("Name", "-")
            price = _instance_price(region, itype, r) if state in ("pending", "running") else 0.0
            r.add("ec2-instance", inst["InstanceId"], f"{itype} {state} {name}", price)

    for nat in aws(region, "ec2", "describe-nat-gateways", "--filter",
                   "Name=state,Values=pending,available").get("NatGateways", []):
        r.add("nat-gateway", nat["NatGatewayId"], nat.get("VpcId", ""), nat_price)

    for lb in aws(region, "elbv2", "describe-load-balancers").get("LoadBalancers", []):
        price = nlb_price if lb.get("Type") == "network" else 0.0225
        r.add(f"elbv2-{lb.get('Type')}", lb["LoadBalancerName"], lb.get("Scheme", ""), price)

    for lb in aws(region, "elb", "describe-load-balancers").get("LoadBalancerDescriptions", []):
        r.add("classic-elb", lb["LoadBalancerName"], lb.get("Scheme", ""), clb_price)

    for vol in aws(region, "ec2", "describe-volumes").get("Volumes", []):
        tags = _tags(vol)
        hourly = vol["Size"] * gp3 / HOURS_PER_MONTH
        if vol["State"] == "available":
            pvc = tags.get("kubernetes.io/created-for/pvc/name")
            origin = f"PVC {tags.get('kubernetes.io/created-for/pvc/namespace')}/{pvc}" if pvc else "unknown origin"
            r.add("ebs-unattached", vol["VolumeId"], f"{vol['Size']} GB {vol['VolumeType']} {origin}", hourly)
        else:
            r.add("ebs-attached", vol["VolumeId"], f"{vol['Size']} GB {vol['VolumeType']}", hourly)

    for addr in aws(region, "ec2", "describe-addresses").get("Addresses", []):
        state = "associated" if addr.get("AssociationId") else "UNASSOCIATED"
        r.add("elastic-ip", addr.get("PublicIp", ""), state, ip_price)

    snaps = aws(region, "ec2", "describe-snapshots", "--owner-ids", "self").get("Snapshots", [])
    if snaps:
        total = sum(s["VolumeSize"] for s in snaps)
        r.add("ebs-snapshots", f"{len(snaps)} snapshots", f"{total} GB (billed per GB-month stored)")
    return r


def sweep_global() -> Report:
    r = Report()
    for zone in aws(None, "route53", "list-hosted-zones").get("HostedZones", []):
        if zone["Config"].get("PrivateZone"):
            r.add("private-hosted-zone", zone["Id"].split("/")[-1], zone["Name"])
    for b in aws(None, "s3api", "list-buckets").get("Buckets", []):
        name = b["Name"]
        if any(k in name for k in ("openshift", "image-registry", "rhcos-gpu-bench")):
            r.add("s3-bucket", name, "storage billed per GB")
    return r


def verify_clean(region: str, infra_id: str, cluster_name: str, base_domain: str) -> Report:
    r = Report()
    tag_key = f"kubernetes.io/cluster/{infra_id}"
    tag_filter = f"Name=tag-key,Values={tag_key}"

    for res in aws(region, "ec2", "describe-instances", "--filters", tag_filter,
                   "Name=instance-state-name,Values=pending,running,stopping,stopped").get("Reservations", []):
        for inst in res.get("Instances", []):
            r.add("ec2-instance", inst["InstanceId"], f"{inst['InstanceType']} {inst['State']['Name']}")

    vpcs = [v["VpcId"] for v in aws(region, "ec2", "describe-vpcs", "--filters", tag_filter).get("Vpcs", [])]
    for v in vpcs:
        r.add("vpc", v)
    # NAT gateways are matched by tag and by VPC. The reference lab grepped the infraID out of
    # columns that never contain it, so that check could not fail.
    nat_filters = [tag_filter]
    if vpcs:
        nat_filters.append(f"Name=vpc-id,Values={','.join(vpcs)}")
    seen = set()
    for flt in nat_filters:
        for nat in aws(region, "ec2", "describe-nat-gateways", "--filter", flt,
                       "Name=state,Values=pending,available").get("NatGateways", []):
            if nat["NatGatewayId"] not in seen:
                seen.add(nat["NatGatewayId"])
                r.add("nat-gateway", nat["NatGatewayId"], nat.get("VpcId", ""))

    # Load balancers carry the cluster tag; names are random for the ingress Classic ELB,
    # so tags are the only reliable match.
    by_arn = {lb["LoadBalancerArn"]: lb for lb in aws(region, "elbv2", "describe-load-balancers").get("LoadBalancers", [])}
    arns = list(by_arn)
    for i in range(0, len(arns), 20):
        for desc in aws(region, "elbv2", "describe-tags", "--resource-arns", *arns[i:i + 20]).get("TagDescriptions", []):
            lb = by_arn[desc["ResourceArn"]]
            if tag_key in _tags(desc) or lb.get("VpcId") in vpcs:
                r.add("elbv2", lb["LoadBalancerName"], lb.get("Type", ""))
    clbs = aws(region, "elb", "describe-load-balancers").get("LoadBalancerDescriptions", [])
    names = [lb["LoadBalancerName"] for lb in clbs]
    for i in range(0, len(names), 20):
        for desc in aws(region, "elb", "describe-tags", "--load-balancer-names", *names[i:i + 20]).get("TagDescriptions", []):
            if tag_key in _tags(desc):
                r.add("classic-elb", desc["LoadBalancerName"])

    for vol in aws(region, "ec2", "describe-volumes", "--filters", tag_filter).get("Volumes", []):
        r.add("ebs-volume", vol["VolumeId"], f"{vol['Size']} GB {vol['State']}")
    for addr in aws(region, "ec2", "describe-addresses", "--filters", tag_filter).get("Addresses", []):
        r.add("elastic-ip", addr.get("PublicIp", ""))
    for sg in aws(region, "ec2", "describe-security-groups", "--filters", tag_filter).get("SecurityGroups", []):
        r.add("security-group", sg["GroupId"], sg.get("GroupName", ""))

    for b in aws(None, "s3api", "list-buckets").get("Buckets", []):
        if infra_id in b["Name"]:
            r.add("s3-bucket", b["Name"])
    for role in aws(None, "iam", "list-roles").get("Roles", []):
        if infra_id in role["RoleName"]:
            r.add("iam-role", role["RoleName"])
    for user in aws(None, "iam", "list-users").get("Users", []):
        if infra_id in user["UserName"]:
            r.add("iam-user", user["UserName"])
    for prof in aws(None, "iam", "list-instance-profiles").get("InstanceProfiles", []):
        if infra_id in prof["InstanceProfileName"]:
            r.add("iam-instance-profile", prof["InstanceProfileName"])

    # Things this tool creates for the hard TTL watchdog.
    prefix = f"rhcos-gpu-bench-{cluster_name}-"
    for role in aws(None, "iam", "list-roles", "--path-prefix", "/apps/rhcos-gpu-bench/").get("Roles", []):
        if role["RoleName"].startswith(prefix):
            r.add("iam-role", role["RoleName"], "watchdog")
    for pol in aws(None, "iam", "list-policies", "--scope", "Local", "--path-prefix", "/apps/rhcos-gpu-bench/").get("Policies", []):
        if pol["PolicyName"].startswith(prefix):
            r.add("iam-policy", pol["PolicyName"], "watchdog")
    for fn in aws(region, "lambda", "list-functions").get("Functions", []):
        if fn["FunctionName"].startswith(prefix):
            r.add("lambda", fn["FunctionName"], "watchdog")
    for sch in aws(region, "scheduler", "list-schedules", "--name-prefix", prefix).get("Schedules", []):
        r.add("schedule", sch["Name"], "watchdog")
    for lg in aws(region, "logs", "describe-log-groups", "--log-group-name-prefix",
                  f"/aws/lambda/{prefix}").get("logGroups", []):
        r.add("log-group", lg["logGroupName"], f"{lg.get('storedBytes', 0)} bytes, watchdog")

    for zone in aws(None, "route53", "list-hosted-zones").get("HostedZones", []):
        zname = zone["Name"]
        if zone["Config"].get("PrivateZone") and zname.startswith(f"{cluster_name}."):
            r.add("private-hosted-zone", zone["Id"].split("/")[-1], zname)
        elif not zone["Config"].get("PrivateZone") and zname == f"{base_domain}.":
            records = aws(None, "route53", "list-resource-record-sets", "--hosted-zone-id",
                          zone["Id"]).get("ResourceRecordSets", [])
            for rec in records:
                if rec["Name"].endswith(f".{cluster_name}.{base_domain}."):
                    r.add("route53-record", rec["Name"], rec["Type"])
    return r


# A finding line of Report.print: "  <kind>  <id>  <cost>  <detail>". Headers ("== ..."), "OK ..." and
# "approx. ..." lines do not match.
_FINDING = re.compile(r"^  ([a-z0-9-]+)\s{2,}(\S+)", re.M)


def parse_sweep_text(text: str) -> set:
    """(kind, id) pairs from a saved sweep (the baseline taken before a cluster is created)."""
    return set(_FINDING.findall(text))


def new_since(baseline_text: str, findings: list) -> list:
    """Findings that were not in the baseline: what the lab may have left behind."""
    before = parse_sweep_text(baseline_text)
    # Compare on the first token of the id, as printed: aggregate rows such as "3 snapshots" keep
    # their count, so a snapshot the lab added still shows up as new.
    return [f for f in findings if (f["kind"], (str(f["id"]).split() or [""])[0]) not in before]


def _cmd_sweep(args) -> int:
    regions = args.region
    if args.all:
        regions = [x["RegionName"] for x in aws(args.region[0], "ec2", "describe-regions").get("Regions", [])]
    total = 0.0
    found = 0
    every = []
    for region in regions:
        rep = sweep_region(region)
        rep.print(f"region {region}")
        total += rep.hourly
        found += len(rep.findings)
        every += rep.findings
    g = sweep_global()
    g.print("global (Route 53 private zones, S3)")
    found += len(g.findings)
    every += g.findings
    print()
    if args.baseline:
        try:
            with open(args.baseline, encoding="utf-8") as fh:
                base = fh.read()
        except OSError:
            print(f"  WARN  no baseline at {args.baseline}; compare the list above by hand")
        else:
            new = new_since(base, every)
            if new:
                print(f"  WARN  {len(new)} resource(s) not in the baseline taken before create; check whether the lab left them:")
                for f in new:
                    print(f"        {f['kind']}  {f['id']}  {f['detail']}")
            else:
                print("  OK    everything above was already there before create (baseline match)")
            print()
    if found == 0:
        print("No billable resources found.")
        return 0
    print(f"Approx. ${total:.4f}/h across the regions scanned (data transfer and S3 storage not included).")
    return 3 if args.fail_on_findings else 0


def _cmd_verify_clean(args) -> int:
    rep = verify_clean(args.region, args.infra_id, args.cluster_name, args.base_domain)
    rep.print(f"leftovers of cluster {args.cluster_name} (infraID {args.infra_id}) in {args.region}")
    print()
    if rep.findings:
        print(f"{len(rep.findings)} leftover resource(s). Re-run './bench aws destroy' first;"
              " delete the rest by hand only after checking each one.")
        return 1
    print("Clean: nothing tagged for this cluster remains.")
    return 0


def register(sub) -> None:
    p = sub.add_parser("aws-sweep", help="region-wide read-only scan for billable resources")
    p.add_argument("--region", action="append", required=True)
    p.add_argument("--all", action="store_true")
    p.add_argument("--fail-on-findings", action="store_true")
    p.add_argument("--baseline", help="sweep output saved before create; report only what is new")
    p.set_defaults(func=_cmd_sweep)

    p = sub.add_parser("aws-verify-clean", help="per-cluster leftover scan after destroy")
    p.add_argument("--region", required=True)
    p.add_argument("--infra-id", required=True)
    p.add_argument("--cluster-name", required=True)
    p.add_argument("--base-domain", required=True)
    p.set_defaults(func=_cmd_verify_clean)

