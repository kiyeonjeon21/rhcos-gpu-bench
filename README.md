# rhcos-gpu-bench

Run standard GPU infrastructure benchmarks on Red Hat Enterprise Linux CoreOS (RHCOS) under OpenShift, and find out which of them run reliably without unsupported changes to the host.

- **Benchmarks:** gpu-burn, NVIDIA NCCL tests (single and multi-node), NVIDIA HPL and HPL-MxP (native and emulated FP64 kept apart), DCGM diagnostics, Oracle Vdbench.
- **Three execution modes** with one result format: OpenShift Jobs (supported), Podman on the node and host-native binaries (both experimental, for comparison).
- **RHEL server mode** for hardware acceptance before OpenShift exists: the same benchmarks and result format on a standalone RHEL GPU server, no containers needed for gpu-burn, NCCL and DCGM.
- **Read-only inventory** of GPUs, drivers, topology, operators and nodes.
- **Reports** in JSON, CSV, Markdown and standalone HTML, plus cross-mode comparison.
- **Air-gapped delivery:** an offline bundle with digest-pinned images, operator mirror config, licenses and checksums, and a sanitized export for results.
- **Disposable AWS lab** with priced, token-approved create steps, runtime limits that work without your laptop, and verified teardown.

Status: implemented and statically validated; partly run on one NVIDIA L4, under OpenShift 4.20 (Mode C) and on a RHEL 9 server without OpenShift (Mode R, including with no outbound network).
Real-hardware results are recorded in [docs/validation-matrix.md](docs/validation-matrix.md) as they happen.
Nothing in this README claims a result that is not in that matrix.

## Requirements

On the machine that runs `./bench` (a laptop or a RHEL 9 bastion):

- `bash` 4.4 or newer, `python3` 3.9 or newer (standard library only), `oc`, `tar`.
- `skopeo` for pushing images and bundles; `podman` or `docker` with buildx for building images.
- For the AWS lab: `aws` CLI v2, `openshift-install` (`./bench tools fetch` downloads pinned, checksum-verified `oc` and `openshift-install` into `./bin`).

On the cluster: OpenShift 4.18 or newer on RHCOS 9 (the AWS lab uses 4.20), NFD and the NVIDIA GPU Operator 26.7.x (`./bench operators install` installs both through OLM).

## Quick start on an existing cluster

```sh
export KUBECONFIG=/path/to/kubeconfig            # never picked up from ~/.kube/config implicitly
./bench preflight                                # local tools and the target cluster, read-only
./bench inventory                                # GPUs, drivers, topology, operators -> results/inventory-*/
./bench setup                                    # onboard: namespace + service accounts (asks you to type the cluster name)
./bench smoke --node <gpu-node>                  # gpu-burn 30 s, NCCL smoke, DCGM r1
./bench run hpl --node <gpu-node> --profile hpl --approve-load
./bench report results/                          # reports/report-<time>/report.{json,csv,md,html}
```

Images built by this repository have to be pushed to a registry the cluster can pull from first:

```sh
./bench images build gpu-burn nccl
./bench images push --set REGISTRY=registry.example.internal/rhcos-gpu-bench   # writes ./images.env
```

HPL and HPL-MxP use NVIDIA's NGC `hpc-benchmarks` image by digest; DCGM uses the image the GPU Operator already runs.

## Quick start on a RHEL GPU server (no OpenShift)

On the server itself, with the NVIDIA driver installed and the toolkit unpacked from the offline bundle (which carries the benchmark binaries in `images/`):

```sh
./bench preflight --mode rhel                    # driver, NVSwitch fabric, which benchmarks can run here
./bench smoke --mode rhel                        # gpu-burn 30 s, NCCL, DCGM r1 if installed
./bench run gpu-burn --mode rhel --profile gpu-burn --approve-load
./bench report results/
```

Details and requirements per benchmark in [docs/execution-modes.md](docs/execution-modes.md#mode-r-a-rhel-server-without-openshift).

## Quick start with an AWS lab cluster

```sh
cp .env.example .env && $EDITOR .env             # AWS profile, region, base domain, pull secret path
./bench tools fetch
./bench preflight
./bench aws plan                                 # prices the cluster, prints an approval token
./bench aws create                               # asks for the token; arms an 8 h hard TTL
./bench setup && ./bench operators install
./bench aws add-gpu                              # prices the GPU node, asks for its own token, 4 h GPU deadline
./bench smoke --node <gpu-node>
./bench aws destroy                              # then verify-clean and a region sweep run automatically
```

See [docs/safety-cost.md](docs/safety-cost.md) for what each step costs and how the limits work.

## Commands

```text
./bench preflight | inventory | report | compare | status          read-only
./bench setup [feature] | operators install|status | images ...     cluster preparation
./bench smoke | run <benchmark> | cleanup                           benchmarks (need --node)
./bench aws plan|create|status|add-gpu|remove-gpu|destroy|verify-clean|sweep|watchdog|budget
./bench bundle create|verify|push | export                          air-gapped delivery
./bench help                                                        all flags
```

## Execution modes

```mermaid
flowchart TB
  B["./bench run gpu-burn --node n1"] --> S["run spec (profile + overrides + detected GPUs)"]
  S --> C["Mode C: Job on n1<br/>restricted-v2, device plugin"]
  S --> P["Mode B: podman on n1<br/>CDI devices, cordoned node"]
  S --> H["Mode A: host process on n1<br/>payload binaries, driver libs from /run/nvidia/driver"]
  C --> R["results/&lt;run&gt;/ run.json metrics.json telemetry.csv events.log raw/"]
  P --> R
  H --> R
```

Mode C is what you should use to validate a cluster.
Modes A and B rely on how the GPU Operator lays out files on the host, which NVIDIA and Red Hat do not document as an interface; they exist to compare against Mode C.
Details in [docs/execution-modes.md](docs/execution-modes.md).

## Safety defaults

- No implicit cluster, no implicit node, and only clusters onboarded with `./bench setup` accept workloads.
- Smoke tests by default; sustained load needs `--approve-load`; busy GPUs are refused.
- `restricted-v2` by default; extra privileges are named, opt-in features recorded with each result.
- Nothing is installed on RHCOS, and BIOS, firmware, kernel parameters, clocks and power limits are never changed.
- Storage tests write only to dedicated, labelled volumes or verified dedicated mounts.
- Billable AWS actions need typed approval; GPU nodes and the whole cluster have independent time limits.

## Documentation

| Document | Content |
| --- | --- |
| [docs/research.md](docs/research.md) | What the design rests on, with sources and confidence labels |
| [docs/architecture.md](docs/architecture.md) | Components, run lifecycle, result layout, safety layers |
| [docs/execution-modes.md](docs/execution-modes.md) | Modes A, B and C in detail |
| [docs/benchmarks.md](docs/benchmarks.md) | Profiles, parameters and pass criteria |
| [docs/airgap.md](docs/airgap.md) | Offline bundle, mirror registry, sanitized export |
| [docs/safety-cost.md](docs/safety-cost.md) | Safety controls and AWS cost controls |
| [docs/troubleshooting.md](docs/troubleshooting.md) | Common failures and fixes |
| [docs/validation-matrix.md](docs/validation-matrix.md) | What has been executed, where |

## Development

```sh
scripts/dev/check.sh        # shellcheck, shfmt, unit tests (3.9 and current), bats, kubeconform, markdownlint
scripts/dev/render-examples.sh   # refresh manifests/examples/ after changing benchlib/manifests.py
```

## License

MIT for this repository's code; see [LICENSE](LICENSE).
Third-party software the toolkit builds or pulls keeps its own license, listed in [docs/research.md](docs/research.md) and in an offline bundle's `LICENSES/`.
Vdbench is not redistributed: you download it from Oracle yourself.
