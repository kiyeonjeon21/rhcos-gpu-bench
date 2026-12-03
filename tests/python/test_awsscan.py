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


if __name__ == "__main__":
    unittest.main()
