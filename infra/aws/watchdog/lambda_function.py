"""Hard TTL for a rhcos-gpu-bench AWS lab cluster.

Invoked once by EventBridge Scheduler at the cluster's deadline. Terminates every EC2 instance
tagged kubernetes.io/cluster/<infraID>. That stops the large hourly charges (GPU, control plane,
workers) even when nobody is at a laptop. NAT gateway, load balancers and EBS left behind cost
cents per hour and are removed by `./bench aws destroy` afterwards; metadata.json is untouched.

The IAM policy only allows TerminateInstances on instances that carry that exact cluster tag,
so a wrong infraID cannot reach anything else in the account.
"""

import json
import os

import boto3


def handler(event, _context):
    infra_id = event["infra_id"]
    region = event.get("region") or os.environ["AWS_REGION"]
    dry_run = bool(event.get("dry_run"))
    ec2 = boto3.client("ec2", region_name=region)
    tag_key = f"kubernetes.io/cluster/{infra_id}"
    ids = []
    pages = ec2.get_paginator("describe_instances").paginate(
        Filters=[
            {"Name": "tag-key", "Values": [tag_key]},
            {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]},
        ]
    )
    for page in pages:
        for res in page["Reservations"]:
            ids.extend(i["InstanceId"] for i in res["Instances"])
    if ids and not dry_run:
        ec2.terminate_instances(InstanceIds=ids)
    result = {"infra_id": infra_id, "region": region, "dry_run": dry_run, "instances": ids}
    print(json.dumps(result))
    return result
