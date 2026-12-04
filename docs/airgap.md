# Air-gapped use

The toolkit runs on a disconnected bastion with `bash`, `python3` (3.9 or newer), `oc`, `tar` and `skopeo`.
Nothing on that side downloads anything.

## What goes into the bundle

`./bench bundle create` runs on a connected machine and writes `dist/rhcos-gpu-bench-<version>-<date>/` and a tar of it:

| Path | Content |
| --- | --- |
| `rhcos-gpu-bench/` | this toolkit: source, profiles, manifests, docs (tracked and untracked files that git does not ignore; never results, secrets or `.env`) |
| `images/<name>.oci.tar` | gpu-burn, nccl and NVIDIA hpc-benchmarks as OCI archives; digests are preserved |
| `images/images.jsonl` | name, source reference, digest and archive of every image |
| `operators/imageset-config.yaml` | oc-mirror v2 image set for NFD (Red Hat catalog), the GPU Operator (certified catalog) and, with `GPU_DRIVER_VERSION`, the driver image |
| `operators/mirror/` | oc-mirror output, only with `--set MIRROR_OPERATORS=1` and `oc-mirror` on the PATH |
| `tools/openshift-client-linux-amd64-rhel9-<ver>.tar.gz` | `oc` for the bastion, checksum verified against mirror.openshift.com |
| `LICENSES/` | license texts and `NOTICE.md` for every bundled component |
| `MANIFEST.json` | toolkit version, git revision, images with digests, creation time |
| `SHA256SUMS` | checksum of every file above |

Vdbench is left out unless you ask for it with `--set INCLUDE_VDBENCH=1`, because its license could not be confirmed to allow redistribution.
Bring the archive into the site yourself and build the image there if your agreement with Oracle allows it.

The DCGM image is not bundled: DCGM diagnostics use the image the GPU Operator already runs, which is in the operator mirror.

Before you create a bundle, build and push the images once on the connected side (`./bench images build`, `./bench images push --set REGISTRY=...`) so the bundle contains exactly the digests you tested.

## Transfer and verify

```sh
# connected side
./bench bundle create --set GPU_CHANNEL=v26.7 --set GPU_DRIVER_VERSION=595.91.07
# -> dist/rhcos-gpu-bench-0.1.0-20261204.tar and .tar.sha256

# disconnected side
sha256sum -c rhcos-gpu-bench-0.1.0-20261204.tar.sha256
tar -xf rhcos-gpu-bench-0.1.0-20261204.tar
cd rhcos-gpu-bench-0.1.0-20261204/rhcos-gpu-bench
./bench bundle verify ..
```

`verify` checks every file against `SHA256SUMS`, reports any file that is not listed, and prints the images and digests recorded in `MANIFEST.json`.
The digest of each image is checked again when it is pushed.

## Load into the mirror registry

```sh
./bench bundle push .. --set REGISTRY=mirror.example.internal:8443/rhcos-gpu-bench
```

- Each image is copied with `skopeo copy --preserve-digests`, and the pushed digest is compared with the bundle's; a mismatch stops the push.
- The resulting references (`registry/name@sha256:...`) are written to `./images.env`, which every later run reads, so results record exactly what ran.
- If the cluster pulls through a different host name than the bastion pushes to, set `REGISTRY_PULL_PREFIX`.
- `TLS_VERIFY=false` exists for lab registries; prefer adding the registry CA to the bastion's trust store.

## Operators

NFD and the GPU Operator come from Red Hat and NVIDIA catalogs, which a disconnected cluster mirrors with oc-mirror like any other operator:

```sh
# connected side, or a partially connected mirror host
oc-mirror --v2 -c operators/imageset-config.yaml file://operators/mirror
# disconnected side
oc-mirror --v2 -c operators/imageset-config.yaml --from file://operators/mirror docker://mirror.example.internal:8443
oc apply -f operators/mirror/working-dir/cluster-resources/
```

Then `./bench operators install` uses the mirrored catalog sources like the online ones.
The GPU Operator's driver image is not part of the operator catalog, and its tag depends on the RHCOS version (`nvcr.io/nvidia/driver:<driver>-rhcos<4.y>`).
Set `--set GPU_DRIVER_VERSION=<driver>` when creating the bundle so it is added to the image set; without it, `bundle create` warns and the driver image has to be mirrored separately.

## RHEL servers without OpenShift

The same bundle serves Mode R on standalone RHEL GPU servers: copy it to the server, verify it, and run `./bench` from `rhcos-gpu-bench/` inside it.
gpu-burn and NCCL binaries are unpacked from `images/*.oci.tar` without a container engine; HPL loads `images/hpc-benchmarks.oci.tar` into the server's podman.
The NVIDIA driver, fabric manager, DCGM and NVIDIA Container Toolkit RPMs are not in the bundle: they come from NVIDIA's CUDA repository for RHEL through the site's own package mirror.

## Results out of the site

`./bench export <run dirs or inventory dirs>` writes a sanitized tar.gz plus checksum.
It replaces node names, cluster domain, API URL, cluster ID, IP and MAC addresses, GPU UUIDs and serial numbers, e-mail addresses and anything that looks like a token, key or pull secret, and drops binary files.
The mapping from placeholders to real values stays in a local file (mode 0600) next to the archive and must not be transferred.
Sanitizing is pattern based; review the archive before it leaves the site.
