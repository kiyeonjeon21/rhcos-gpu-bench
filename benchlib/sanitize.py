"""Sanitized export of result and inventory directories.

Results from a customer site often have to leave through an approval process. The export:

- replaces node names, the cluster's domain, the API URL, cluster ID, IPv4/IPv6 addresses,
  MAC addresses, e-mail addresses and GPU/board serial numbers with stable placeholders
  (the same value always maps to the same placeholder, so the data stays comparable),
- removes anything that looks like a credential (bearer tokens, OpenShift tokens, AWS keys,
  JWTs, PEM blocks, registry auths),
- keeps GPU UUIDs as salted hashes so runs on the same GPU can still be correlated,
- writes the mapping to a separate file that stays on the exporting machine,
- drops files it cannot inspect (anything that is not UTF-8 text).

Sanitizing is best effort. The archive carries a manifest of what was replaced so a reviewer
knows what to check, and the review itself is still required.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import sys
import tarfile
import time

from .errors import UserError

TEXT_EXT = {".json", ".txt", ".log", ".csv", ".xml", ".html", ".md", ".yaml", ".yml", ".fields", ".params",
            ".dat", ".err", ".env", ""}

SECRET_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[REDACTED-PRIVATE-KEY]"),
    (re.compile(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.S), "[REDACTED-CERTIFICATE]"),
    (re.compile(r"sha256~[A-Za-z0-9_\-]{20,}"), "[REDACTED-OCP-TOKEN]"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{20,}"), r"\1[REDACTED-TOKEN]"),
    (re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"), "[REDACTED-JWT]"),
    (re.compile(r"\b(AKIA|ASIA)[A-Z0-9]{16}\b"), "[REDACTED-AWS-KEY-ID]"),
    (re.compile(r"(?i)(aws_secret_access_key\s*[=:]\s*)\S+"), r"\1[REDACTED]"),
    (re.compile(r'("auth"\s*:\s*")[A-Za-z0-9+/=]{16,}(")'), r"\1[REDACTED]\2"),
    # Not preceded by a letter: "api_token: x" is a credential, "automountServiceAccountToken: false" is not.
    (re.compile(r"(?i)(?<![A-Za-z])((?:password|passwd|secret|token)\s*[=:]\s*)\S+"), r"\1[REDACTED]"),
]

IPV4 = re.compile(r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])")
# IPv6 candidates are validated with the ipaddress module: a plain regex also matches clock times
# like 12:34:56 and C++ scopes like std::string.
IPV6_CANDIDATE = re.compile(r"(?<![0-9A-Za-z:.])[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}(?![0-9A-Za-z:])")
MAC = re.compile(r"\b(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}\b")
EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
GPU_UUID = re.compile(r"\b(GPU|MIG)-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
SERIAL_XML = re.compile(r"(<(?:serial|board_id|module_id|board_part_number)>)([^<]+)(</)")
SERIAL_JSON = re.compile(r'("serial"\s*:\s*")([^"]+)(")')
# Addresses that identify nothing about a site and are kept for readability.
KEEP_IPS = {"0.0.0.0", "127.0.0.1", "255.255.255.255"}


class Sanitizer:
    def __init__(self, salt: str):
        self.salt = salt
        self.map: dict = {}
        self.counts: dict = {}
        self.literals: list = []  # (original, placeholder), longest first

    def _placeholder(self, kind: str, value: str) -> str:
        key = (kind, value)
        if key not in self.map:
            n = sum(1 for k in self.map if k[0] == kind) + 1
            self.map[key] = f"{kind}-{n}"
        self.counts[kind] = self.counts.get(kind, 0) + 1
        return self.map[key]

    def add_literal(self, value: str, placeholder: str) -> None:
        if value and len(value) >= 3 and all(v != value for v, _ in self.literals):
            self.literals.append((value, placeholder))
            self.literals.sort(key=lambda kv: -len(kv[0]))
            self.map[("literal", value)] = placeholder

    def learn(self, run_or_inventory: dict) -> None:
        cluster = run_or_inventory.get("cluster") or {}
        api = cluster.get("api") or run_or_inventory.get("collection", {}).get("cluster_api") or ""
        m = re.match(r"https?://api\.([^:/]+)", api)
        if m:
            self.add_literal(m.group(1), "cluster.example")
        if api:
            self.add_literal(api, "https://api.cluster.example:6443")
        cid = cluster.get("id") or cluster.get("cluster_id")
        if cid:
            self.add_literal(cid, "00000000-0000-0000-0000-000000000000")
        nodes = list(run_or_inventory.get("nodes") or [])
        nodes += [n.get("name") for n in cluster.get("nodes") or [] if isinstance(n, dict)]
        nodes += list((run_or_inventory.get("gpu_nodes") or {}).keys())
        for n in nodes:
            if n and ("literal", n) not in self.map:
                ph = self._placeholder("node", n)
                self.add_literal(n, ph)
                # Run IDs and directory names carry the short host name; on AWS it encodes the
                # node's private IP (ip-10-0-20-170). Map it to the same placeholder.
                short = n.split(".", 1)[0]
                if short != n:
                    self.add_literal(short, ph)

    def text(self, s: str) -> str:
        for rx, repl in SECRET_PATTERNS:
            s, n = rx.subn(repl, s)
            if n:
                self.counts["secret"] = self.counts.get("secret", 0) + n
        for value, ph in self.literals:
            if value in s:
                self.counts["literal"] = self.counts.get("literal", 0) + s.count(value)
                s = s.replace(value, ph)
        s = GPU_UUID.sub(lambda m: f"{m.group(1)}-{self._hash(m.group(0))}", s)
        s = SERIAL_XML.sub(lambda m: m.group(1) + self._placeholder("serial", m.group(2)) + m.group(3), s)
        s = SERIAL_JSON.sub(lambda m: m.group(1) + self._placeholder("serial", m.group(2)) + m.group(3), s)
        s = EMAIL.sub(lambda m: self._placeholder("email", m.group(0)) + "@example.invalid", s)
        s = MAC.sub(lambda m: self._placeholder("mac", m.group(0).lower()), s)
        s = IPV4.sub(lambda m: m.group(0) if m.group(0) in KEEP_IPS else self._placeholder("ipv4", m.group(0)), s)
        s = IPV6_CANDIDATE.sub(self._ipv6, s)
        return s

    def _ipv6(self, m) -> str:
        cand = m.group(0)
        try:
            addr = ipaddress.IPv6Address(cand)
        except ValueError:
            return cand
        if addr.is_loopback or addr.is_unspecified or len([g for g in cand.split(":") if g]) < 2:
            return cand
        return self._placeholder("ipv6", str(addr))

    def _hash(self, value: str) -> str:
        h = hashlib.sha256((self.salt + value).encode()).hexdigest()
        self.counts["gpu-uuid"] = self.counts.get("gpu-uuid", 0) + 1
        return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def _learn_from(src: str, san: Sanitizer) -> None:
    for root, _, files in os.walk(src):
        for f in files:
            if f in ("run.json", "inventory.json", "collection.json"):
                try:
                    with open(os.path.join(root, f), encoding="utf-8") as fh:
                        san.learn(json.load(fh))
                except ValueError:
                    pass


def export(paths: list, out: str, salt: str | None = None) -> dict:
    if not paths:
        raise UserError("nothing to export")
    for p in paths:
        if not os.path.isdir(p):
            raise UserError(f"not a directory: {p}")
    san = Sanitizer(salt or secrets.token_hex(16))
    for p in paths:
        _learn_from(p, san)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    stage = os.path.join(out, f"rhcos-gpu-bench-export-{stamp}")
    os.makedirs(stage)
    dropped, written = [], 0
    for p in paths:
        for root, _, files in os.walk(p):
            for f in files:
                srcf = os.path.join(root, f)
                rel = os.path.relpath(srcf, os.path.dirname(os.path.normpath(p)))
                rel = san.text(rel)
                ext = os.path.splitext(f)[1].lower()
                if ext not in TEXT_EXT or os.path.islink(srcf):
                    dropped.append(rel)
                    continue
                try:
                    with open(srcf, encoding="utf-8") as fh:
                        content = fh.read()
                except UnicodeDecodeError:
                    dropped.append(rel)
                    continue
                dst = os.path.join(stage, rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, "w", encoding="utf-8") as fh:
                    fh.write(san.text(content))
                written += 1
    manifest = {
        "schema": "rhcos-gpu-bench/export/v1",
        "created_at": stamp,
        "files": written,
        "dropped_files": sorted(dropped),
        "replacements": dict(sorted(san.counts.items())),
        "note": "Sanitizing is best effort. Review the archive before releasing it.",
    }
    with open(os.path.join(stage, "EXPORT-MANIFEST.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
    archive = stage + ".tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(stage, arcname=os.path.basename(stage))
    shutil.rmtree(stage)
    mapping = archive.replace(".tar.gz", ".mapping.json")
    fd = os.open(mapping, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"salt": san.salt, "map": [{"kind": k, "original": v, "placeholder": p}
                                              for (k, v), p in sorted(san.map.items())]}, fh, indent=2)
    with open(archive, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
    with open(archive + ".sha256", "w", encoding="utf-8") as fh:
        fh.write(f"{digest}  {os.path.basename(archive)}\n")
    return {"archive": archive, "sha256": digest, "mapping": mapping, **manifest}


def _cmd(args) -> int:
    res = export(args.paths, args.out)
    print(f"archive : {res['archive']}")
    print(f"sha256  : {res['sha256']}")
    print(f"files   : {res['files']} written, {len(res['dropped_files'])} dropped (not text)")
    print(f"replaced: {', '.join(f'{k} {v}' for k, v in res['replacements'].items()) or 'nothing'}")
    print(f"mapping : {res['mapping']} (keep this file; do not send it)")
    return 0


def mask_secrets(line: str) -> str:
    """Credentials only (no host names or addresses): for live console output such as the installer's."""
    for rx, repl in SECRET_PATTERNS:
        line = rx.sub(repl, line)
    return line


def _cmd_mask_stream(_args) -> int:
    for line in sys.stdin:
        sys.stdout.write(mask_secrets(line))
        sys.stdout.flush()
    return 0


def register(sub) -> None:
    m = sub.add_parser("mask-stream", help="copy stdin to stdout with credentials masked")
    m.set_defaults(func=_cmd_mask_stream)
    p = sub.add_parser("export", help="sanitized archive of result/inventory directories")
    p.add_argument("paths", nargs="+")
    p.add_argument("--out", required=True)
    p.set_defaults(func=_cmd)
