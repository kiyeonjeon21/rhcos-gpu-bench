# Agent instructions

Instructions for coding agents working in this repository.

## Project

GPU benchmark toolkit for RHCOS / OpenShift.
Read [README.md](README.md) and [docs/architecture.md](docs/architecture.md) first.

## Rules

- Shell orchestrates, Python parses and renders.
  Anything that reads JSON, writes YAML, computes a value or produces a report goes into `benchlib/` with a unit test.
- Python is standard library only and must run on Python 3.9 (`from __future__ import annotations` where needed).
- Shell targets bash 4.4+, passes `shellcheck` and `shfmt -i 2 -bn -ci`.
- No `jq`, `yq`, `envsubst` or other extra tools on the bastion side.
- Every Kubernetes object comes from `benchlib/manifests.py`.
  After changing it, run `scripts/dev/render-examples.sh` and review the diff in `manifests/examples/`.
- Parsers are tested against fixtures in `tests/fixtures/outputs/`.
  Fixtures captured from real runs are named `captured-*`; synthetic ones `synthetic-*`, and their format must come from the upstream source, not from memory.
- `scripts/dev/check.sh` must pass before a commit.
- No em dash characters anywhere; use a plain hyphen.
- Long Markdown files: one sentence per line.

## Safety invariants

Do not weaken these without an explicit decision from the maintainer:

- No implicit cluster (`~/.kube/config` is never used on its own) and no implicit node.
- Write actions only on clusters onboarded with `./bench setup` (label plus cluster ID on the namespace).
- Sustained load needs `--approve-load`; GPU-idle check before GPU work.
- Mode C fits `restricted-v2`; any extra privilege is a named feature with its own service account and is recorded in `run.json`.
- Nothing is installed on RHCOS; no BIOS, firmware, kernel parameter, clock or power limit changes.
- Storage tests never write to unlabelled PVCs, system disks or raw devices.
- Billable AWS actions need a typed token; `--yes` never skips it.
- Never call `aws sts get-caller-identity`.
- Never commit secrets, `.env`, `images.env`, `clusters/`, `results/` or `reports/`.

## Validation matrix

`docs/validation-matrix.md` records only what was executed.
Never mark an unexecuted test as passed, and never claim A100, B200 or B300 results without a run on that hardware.
