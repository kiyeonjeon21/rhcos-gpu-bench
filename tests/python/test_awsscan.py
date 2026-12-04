"""verify-clean against a fake AWS CLI: the checks have to find leftovers, not just run."""

import unittest
from unittest import mock

from benchlib import awsscan

INFRA = "gpubench-x7k2p"
TAG = f"kubernetes.io/cluster/{INFRA}"
WD = "rhcos-gpu-bench-gpubench-"


def fake_aws(leftovers: bool):
    def responder(region, *args):
        cmd = " ".join(args[:2])
        if not leftovers:
            return {}
        if cmd == "ec2 describe-instances":
            return {"Reservations": [{"Instances": [
                {"InstanceId": "i-0gpu", "InstanceType": "g6.xlarge", "State": {"Name": "stopped"}}]}]}
        if cmd == "ec2 describe-vpcs":
            return {"Vpcs": [{"VpcId": "vpc-1"}]}
        if cmd == "ec2 describe-nat-gateways":
            # Only the VPC filter finds this one (the tag was not propagated).
            if any(a.startswith("Name=vpc-id") for a in args):
                return {"NatGateways": [{"NatGatewayId": "nat-1", "VpcId": "vpc-1"}]}
            return {"NatGateways": []}
        if cmd == "elbv2 describe-load-balancers":
            return {"LoadBalancers": [
                {"LoadBalancerArn": "arn:lb/int", "LoadBalancerName": "gpubench-int", "Type": "network", "VpcId": "vpc-1"},
                {"LoadBalancerArn": "arn:lb/other", "LoadBalancerName": "someone-else", "Type": "application",
                 "VpcId": "vpc-9"}]}
        if cmd == "elbv2 describe-tags":
            return {"TagDescriptions": [{"ResourceArn": "arn:lb/int", "Tags": []},
                                        {"ResourceArn": "arn:lb/other", "Tags": []}]}
        if cmd == "elb describe-load-balancers":
            return {"LoadBalancerDescriptions": [{"LoadBalancerName": "a1b2c3"}, {"LoadBalancerName": "zzz"}]}
        if cmd == "elb describe-tags":
            return {"TagDescriptions": [{"LoadBalancerName": "a1b2c3", "Tags": [{"Key": TAG, "Value": "owned"}]},
                                        {"LoadBalancerName": "zzz", "Tags": []}]}
        if cmd == "ec2 describe-volumes":
            return {"Volumes": [{"VolumeId": "vol-pvc", "Size": 200, "State": "available"}]}
        if cmd == "lambda list-functions":
            return {"Functions": [{"FunctionName": f"{WD}ttl"}, {"FunctionName": "unrelated"}]}
        if cmd == "logs describe-log-groups":
            return {"logGroups": [{"logGroupName": f"/aws/lambda/{WD}ttl", "storedBytes": 512}]}
        if cmd == "iam list-roles" and "--path-prefix" in args:
            return {"Roles": [{"RoleName": f"{WD}ttl-lambda"}]}
        if cmd == "route53 list-hosted-zones":
            return {"HostedZones": [{"Id": "/hostedzone/Z1", "Name": "example.com.", "Config": {"PrivateZone": False}}]}
        if cmd == "route53 list-resource-record-sets":
            return {"ResourceRecordSets": [{"Name": "api.gpubench.example.com.", "Type": "A"},
                                           {"Name": "www.example.com.", "Type": "A"}]}
        return {}
    return responder


class VerifyClean(unittest.TestCase):
    def run_scan(self, leftovers):
        with mock.patch.object(awsscan, "aws", side_effect=fake_aws(leftovers)):
            return awsscan.verify_clean("us-east-1", INFRA, "gpubench", "example.com")

    def test_clean_account_reports_nothing(self):
        self.assertEqual(self.run_scan(False).findings, [])

    def test_every_kind_of_leftover_is_found(self):
        found = {(f["kind"], f["id"]) for f in self.run_scan(True).findings}
        expected = {
            ("ec2-instance", "i-0gpu"), ("vpc", "vpc-1"), ("nat-gateway", "nat-1"),
            ("elbv2", "gpubench-int"), ("classic-elb", "a1b2c3"), ("ebs-volume", "vol-pvc"),
            ("lambda", f"{WD}ttl"), ("log-group", f"/aws/lambda/{WD}ttl"), ("iam-role", f"{WD}ttl-lambda"),
            ("route53-record", "api.gpubench.example.com."),
        }
        self.assertEqual(expected - found, set())
        # Nothing belonging to someone else.
        ids = {i for _, i in found}
        for other in ("someone-else", "zzz", "unrelated", "www.example.com."):
            self.assertNotIn(other, ids)


class Baseline(unittest.TestCase):
    # Shape of Report.print output, as saved by `aws create` and shown by `aws sweep`.
    BEFORE = """== region us-east-1
  ec2-instance   i-0ff6afa2a3568cc7f                        c6i.xlarge stopped winvm
  elastic-ip     18.205.202.95                   $0.0050/h  associated
  ebs-snapshots  3 snapshots                                700 GB (billed per GB-month stored)
  approx. $0.0319/h ($0.77/day) on what is priced above
== global (Route 53 private zones, S3)
  OK    nothing found
"""

    def test_added_snapshot_is_new(self):
        now = [{"kind": "ebs-snapshots", "id": "4 snapshots", "detail": ""}]
        self.assertEqual(len(awsscan.new_since(self.BEFORE, now)), 1)

    def test_parse(self):
        self.assertEqual(awsscan.parse_sweep_text(self.BEFORE),
                         {("ec2-instance", "i-0ff6afa2a3568cc7f"), ("elastic-ip", "18.205.202.95"), ("ebs-snapshots", "3")})

    def test_only_new_resources_are_reported(self):
        now = [{"kind": "ec2-instance", "id": "i-0ff6afa2a3568cc7f", "detail": ""},
               {"kind": "ebs-snapshots", "id": "3 snapshots", "detail": "700 GB"},
               {"kind": "nat-gateway", "id": "nat-0abc", "detail": "available"}]
        self.assertEqual([f["id"] for f in awsscan.new_since(self.BEFORE, now)], ["nat-0abc"])


if __name__ == "__main__":
    unittest.main()
