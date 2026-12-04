# Architecture

## Goals that shaped it

- Run from a bastion with `bash`, `python3` (3.9 or newer, standard library only), `oc` and, for image work, `skopeo`.
  No `jq`, `yq`, pip packages, Ansible or Go toolchain.
- Work the same in a disconnected site as on a laptop with internet access.
- Default to read-only. Every write is explicit, every privilege is named, every billable action is approved with a token tied to what will be billed.
- One result format for every benchmark and every execution mode, so results compare directly.

## Layout

```text
bench                         CLI entry point: ./bench <command> [subcommand] [flags]
scripts/lib/                  shell libraries sourced by bench
  common.sh                   flags, output, typed approvals, .env loading
  cluster.sh                  target selection, onboarding guard, GPU-idle gate
  aws.sh  olm.sh              AWS helpers, OLM subscribe/approve/wait
  run.sh  nodeexec.sh         run lifecycle for Modes A/B/C, host transport (agent pod or SSH)
scripts/cmd/<command>.sh      one file per command, defines cmd_<command>
scripts/payload/              entry.sh (run wrapper) and kubexec.sh (MPI rsh agent through oc exec)
scripts/inventory/            node-facts.sh (read-only host probe)
scripts/dev/                  check.sh (all static checks), render-examples.sh
benchlib/                     Python helpers: python3 -m benchlib <command>
profiles/aws|gpu|benchmarks/  KEY=VALUE profiles (parsed, never sourced, by Python)
profiles/images.env           default image references
containers/<name>/            Containerfiles for gpu-burn, nccl, vdbench
infra/aws/                    install-config template, AWS hard-TTL Lambda and IAM documents
manifests/watchdog/           in-cluster GPU deadline CronJob
manifests/examples/           every Kubernetes object the toolkit creates, rendered for review
tests/                        Python unit tests, bats CLI tests, fixtures
```

Shell orchestrates; Python parses and renders.
Anything that reads JSON, renders YAML, computes a value or writes a report is in `benchlib/`, which has unit tests and runs on Python 3.9.
The shell side never builds YAML by string concatenation.

## Components

```mermaid
flowchart LR
  subgraph Bastion["Bastion / laptop"]
    CLI["./bench"] --> PY["benchlib (python3 -m benchlib)"]
    CLI --> OC["oc"]
    CLI --> SK["skopeo / podman"]
    CLI --> AWS["aws CLI (lab only)"]
  end
  subgraph Cluster["OpenShift cluster"]
    NS["namespace rhcos-gpu-bench<br/>(label + cluster-id annotation)"]
    JOB["Mode C: Job / worker + launcher pods"]
    AG["Mode A/B: node agent pod<br/>(only with setup host-modes)"]
    GPUOP["GPU Operator<br/>driver pod, device plugin, CDI specs"]
    WD["GPU watchdog CronJob (lab)"]
  end
  subgraph Node["GPU node (RHCOS)"]
    POD["benchmark container"]
    PODMAN["podman (Mode B)"]
    HOST["systemd-run transient unit (Mode A)"]
    DRV["/run/nvidia/driver"]
  end
  OC --> NS --> JOB --> POD
  OC --> AG --> PODMAN
  AG --> HOST
  HOST -. libcuda .-> DRV
  GPUOP --> DRV
  AWS --> TTL["EventBridge Scheduler + Lambda<br/>hard TTL (lab)"]
```

## One run, any mode

```mermaid
sequenceDiagram
  participant U as ./bench run
  participant P as benchlib
  participant K as cluster
  participant N as node
  U->>K: need_cluster, ensure_onboarded, node exists, GPUs allocatable
  U->>K: nvidia-smi --query-gpu through the driver pod
  U->>P: run-spec (profile + overrides + GPU facts)
  P-->>U: run-spec.json (command, image, files, timeout, load class, security)
  U->>U: refuse sustained load without --approve-load
  U->>K: GPU-idle gate (no GPU pods, no compute processes)
  U->>N: kernel log mark (Xid baseline)
  alt Mode C
    U->>K: apply ConfigMap + Job (restricted-v2)
    K->>N: pod runs entry.sh
    U->>K: wait for .done, copy /results, touch .collected
  else Mode B
    U->>K: cordon check, pre-pull through CRI-O, node agent pod
    U->>N: podman run --device <CDI name> entry.sh
  else Mode A
    U->>K: cordon check, pre-pull, node agent pod
    U->>N: copy payload out of the image, systemd-run entry.sh
  end
  U->>N: kernel log since mark -> events.log
  U->>P: parse -> metrics.json, run-finalize -> run.json
  U->>K: cleanup (objects, agent, uncordon what we cordoned)
```

The run spec is built once, in Python, from the benchmark profile, `--set` overrides, the GPU facts read from the node and the image references.
Each mode only decides how to start `entry.sh` with the same command and environment.
`entry.sh` is POSIX `sh` so it runs unchanged in UBI images, the NGC image and on the RHCOS host.

Mode R (a standalone RHEL server) follows the same sequence without the cluster: GPU facts and the idle gate come from the server's own `nvidia-smi`, the payload is unpacked from the bundle's OCI archive (`benchlib/ociextract.py`), and `entry.sh` runs in the foreground (or under podman for the NGC image).
The parse and finalize steps are shared code (`run_finish`), so its `run.json` differs only in naming the server instead of a cluster.

## Result directory

```text
results/<UTC timestamp>-<benchmark>-<mode>-<node>/
  run-spec.json        what was requested
  run.json             what happened: status, exit code, timestamps, image digest, cluster, notes, deviations
  metrics.json         parsed metrics, telemetry summary, GPU health before/after, Xid lines
  gpu-facts.csv        GPUs as seen before the run
  events.log           new NVRM/Xid kernel messages during the run, per node
  manifests.yaml       Mode C objects applied
  podman-command.txt   Mode B / Mode R (podman) command line;  host-command.txt  Mode A / Mode R command line
  raw/
    stdout.log stderr.log exit_code started_at finished_at command.txt wrapper.log
    telemetry.csv telemetry.fields nvidia-smi-before.xml nvidia-smi-after.xml topology.txt nvlink.txt
    <benchmark-specific outputs> (dcgm-diag.json, vdbench-output/, HPL output in stdout)
```

`status` in `run.json` is one of:

- `passed`: exit code 0 and the benchmark's own correctness check passed (gpu-burn per-GPU OK, NCCL no wrong values, HPL residual PASSED, DCGM no failed test).
- `failed`: non-zero exit, or the correctness check failed.
- `timeout`: the wrapper's timeout fired (exit 124).
- `unparsed`: exit 0 but the output did not have the expected shape; nothing is claimed.
- `error`: no exit code was collected (the pod or container never got that far).

## Safety layers

The order in which a write action is checked:

1. Target cluster: chosen explicitly (`--kubeconfig`, the lab's kubeconfig, or `$KUBECONFIG`); `~/.kube/config` is never used implicitly; the target must be OpenShift.
2. Onboarding: the benchmark namespace must carry the onboarding label and this cluster's ID; a kubeconfig that silently points at another cluster fails here.
3. Node: `--node` is required; nothing picks a node.
4. Load class: sustained load needs `--approve-load`.
5. GPU idle: no pods holding GPUs on the node and no compute processes in `nvidia-smi`.
6. Privilege: Mode C fits `restricted-v2`; anything more is a named feature enabled by `./bench setup <feature>` with typed confirmation, and every deviation is recorded in `run.json`.
7. Modes A/B: the node must be cordoned (or `--cordon`), host access must be enabled, and storage tests only write to verified dedicated mounts.
8. Cleanup: an `EXIT` trap removes run objects, the node agent and host temp directories, and uncordons only nodes this run cordoned.
   Jobs carry `activeDeadlineSeconds` and `ttlSecondsAfterFinished` so the cluster cleans up even when the bastion disappears.

See [safety-cost.md](safety-cost.md) for the AWS side.
