# Safety and cost controls

## Cluster safety

| Risk | Control |
| --- | --- |
| Running against the wrong cluster | No implicit target: `--kubeconfig`, the lab kubeconfig or an explicit `$KUBECONFIG`; `~/.kube/config` is never used on its own. Write commands also require the benchmark namespace to carry this cluster's ID, written by `./bench setup` after you type the cluster's infrastructure name. |
| Running on the wrong node | `--node` is required for anything that uses a GPU. Nothing picks a node. |
| Disturbing workloads | Before GPU work: no pods holding `nvidia.com/gpu` on the node and no compute processes in `nvidia-smi`. Mode C pods request GPUs through the scheduler. Modes A/B need a cordoned node. |
| Unintended sustained load | `smoke` profiles are short. Sustained profiles (burn, full NCCL sweep, HPL, DCGM r3/r4, Vdbench) need `--approve-load`. |
| Privilege creep | Mode C runs under `restricted-v2` with no service account token. Every extra privilege is a named feature (`host-modes`, `privileged-diag`, `rdma`) bound to a dedicated service account, granted by `./bench setup <feature>` after typed confirmation and removed by `./bench setup disable <feature>`. Each run records its security context and any deviation in `run.json`. |
| Silent security bypass | SELinux labels, SCCs and seccomp stay on by default. Disabling SELinux separation in Mode B (`PODMAN_LABEL_DISABLE=1`) or running DCGM privileged is a per-run choice that is written into the result. |
| Host modification | Nothing is installed on RHCOS. Mode A copies files into `/var/tmp/rhcos-gpu-bench/<run>` and removes them. No kernel parameters, clocks, power limits, BIOS or firmware are touched, ever. |
| Writing to the wrong storage | Vdbench writes only to a PVC the tool creates, to an existing PVC labelled `rhcos-gpu-bench.io/test-volume=true`, or (Modes A/B) to a directory that is its own mount point on a device other than the system disk. Raw block devices are not supported. |
| Runaway runs | Wrapper timeout per benchmark, `activeDeadlineSeconds` on Jobs, `RuntimeMaxSec` on host units, and a cleanup trap on exit. `./bench cleanup` removes anything left by an interrupted run and uncordons only nodes carrying this tool's annotation. |
| Secrets in logs and Git | `.env`, `secrets/`, `clusters/`, results and reports are gitignored. Pull secrets go to the installer through the environment of one process, never argv. Installer output passes through a credential mask, so the kubeadmin password is never printed. `./bench export` sanitizes before anything leaves a site. |

## AWS cost controls

Every billable step is approved separately, with a typed token tied to what it will bill:

1. `./bench aws plan` renders the install-config, prices the cluster from the AWS Price List API (cached per day, dated in the output) and prints an approval token.
   The token is a hash of the install-config without secrets, region, version, profile and hourly estimate; if any of them changes, the token changes.
2. `./bench aws create` checks credentials, the Route 53 zone, service quotas (subtracting running instances) and existing clusters, records a baseline of what is already billing in the region, then asks for the token.
3. `./bench aws add-gpu [N]` prices the GPU node(s), checks the G/VT or P vCPU quota headroom, sets a GPU deadline and asks for its own token.
   The instance type is never substituted: if it is not available, the command fails.
4. `./bench aws destroy` asks for the cluster name, runs `openshift-install destroy`, then `verify-clean` and a region sweep.

### Runtime limits that do not depend on your laptop

- **GPU deadline (in cluster):** `add-gpu` annotates the GPU MachineSet with an expiry (`GPU_MAX_HOURS`, default 4) and installs a CronJob that scales any expired GPU MachineSet to zero every 5 minutes.
- **Hard TTL (AWS side):** `create` arms a one-shot EventBridge Scheduler schedule that invokes a small Lambda at `CLUSTER_MAX_HOURS` (default 8).
  The Lambda terminates every instance tagged `kubernetes.io/cluster/<infraID>`, and its IAM policy only allows terminating instances with that exact tag.
  It does not delete the cluster; NAT gateway, load balancers and volumes (cents per hour) stay until `./bench aws destroy`.
  `./bench aws watchdog status|extend|disarm|test` manages it.
  Its IAM roles and policies live under the path `/apps/rhcos-gpu-bench/` and are tagged; `destroy` removes them, the function, the schedule and the log group.
- **Budget alert (optional):** `./bench aws budget` creates a monthly AWS Budget with an e-mail alert. Budgets lag usage by 8 to 24 hours, so this is a backstop only.

### Tracking cost

`clusters/<name>/cost-ledger.jsonl` records every change in the hourly rate (create, add-gpu, remove-gpu, destroy).
`./bench aws status` shows the running estimate; `destroy` prints the total.
These are list-price estimates; the AWS bill is the source of truth.

Reference prices from the Price List API, us-east-1, 2026-12-03:

| Item | $/h |
| --- | --- |
| minimal cluster (3x m6i.xlarge, 2x m6i.large, NAT, 2 NLB, 1 CLB, IPv4, gp3) | 0.9638 |
| + 1x g6.xlarge (1x L4) | 0.8048 |
| + 1x g6.12xlarge (4x L4) | 4.6016 |

### Confirming nothing is left

- `verify-clean` looks up everything the installer and this tool create, by the cluster tag, by VPC and by the names this tool uses: instances, VPC, NAT gateways, ELBv2 and Classic ELBs, EBS volumes (including PVC volumes), Elastic IPs, security groups, S3 buckets, IAM roles/users/instance profiles, watchdog roles, policies, Lambda, schedule and log group, private hosted zone and records in the public zone.
- `sweep` lists every billable resource in the region regardless of tags, with an hourly estimate, so leftovers whose infraID was lost are still visible.
  Compare it with `clusters/<name>/sweep-before.txt` to tell new leftovers from things that were already there.
- Both only describe and list; neither deletes anything.
