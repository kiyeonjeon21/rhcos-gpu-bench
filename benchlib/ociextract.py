"""Extract one directory from an OCI image archive without a container engine.

Mode R (a RHEL server without OpenShift) runs the same gpu-burn and nccl binaries as the other
modes. They live in the images under /opt/rhcos-gpu-bench/payload, and the offline bundle carries
the images as OCI archives (`skopeo copy ... oci-archive:`). This module reads such an archive
with the standard library only, so a hardware team's server needs neither podman nor network:

- picks the linux/amd64 manifest when the archive holds an image index,
- applies the layers in order, keeping only paths under the requested prefix,
- honours whiteouts (deleted files and opaque directories) between layers,
- verifies every blob it reads against its sha256 digest,
- refuses absolute paths, "..", and links or parent directories that point outside the output.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import posixpath
import shutil
import tarfile

from .errors import UserError

_INDEX_TYPES = ("application/vnd.oci.image.index.v1+json",
                "application/vnd.docker.distribution.manifest.list.v2+json")


class _HashingReader:
    """File-like wrapper that hashes everything read through it."""

    def __init__(self, fh):
        self._fh = fh
        self.sha = hashlib.sha256()

    def read(self, n=-1):
        data = self._fh.read(n)
        self.sha.update(data)
        return data

    def drain(self):
        while self.read(1 << 20):
            pass


class OciArchive:
    def __init__(self, path: str):
        if not os.path.isfile(path):
            raise UserError(f"no such image archive: {path}")
        try:
            self._tar = tarfile.open(path, "r:")
        except tarfile.TarError as exc:
            raise UserError(f"{path} is not a tar archive: {exc}") from exc
        self._members = {m.name.lstrip("./"): m for m in self._tar.getmembers()}
        if "index.json" not in self._members:
            self._tar.close()
            raise UserError(f"{path} is not an OCI archive (no index.json)")

    def close(self):
        self._tar.close()

    def _blob_member(self, digest: str):
        algo, _, hexd = digest.partition(":")
        if algo != "sha256" or not hexd:
            raise UserError(f"unsupported digest {digest}")
        m = self._members.get(f"blobs/sha256/{hexd}")
        if m is None:
            raise UserError(f"blob {digest} missing from the archive")
        return m

    def blob_bytes(self, digest: str) -> bytes:
        data = self._tar.extractfile(self._blob_member(digest)).read()
        if "sha256:" + hashlib.sha256(data).hexdigest() != digest:
            raise UserError(f"blob {digest} does not match its digest (corrupted archive?)")
        return data

    def blob_stream(self, digest: str) -> _HashingReader:
        return _HashingReader(self._tar.extractfile(self._blob_member(digest)))

    def manifest(self) -> tuple:
        """(manifest digest, manifest dict) of the linux/amd64 image."""
        index = json.loads(self._tar.extractfile(self._members["index.json"]).read())
        descs = index.get("manifests") or []
        if not descs:
            raise UserError("the archive's index.json lists no image")
        desc = descs[0]
        for _ in range(3):
            if desc.get("mediaType") not in _INDEX_TYPES:
                break
            sub = json.loads(self.blob_bytes(desc["digest"]))
            amd = [d for d in sub.get("manifests") or []
                   if (d.get("platform") or {}).get("os") == "linux" and (d.get("platform") or {}).get("architecture") == "amd64"]
            if not amd:
                raise UserError("the archive has no linux/amd64 image")
            desc = amd[0]
        return desc["digest"], json.loads(self.blob_bytes(desc["digest"]))


def _inside(root: str, path: str) -> bool:
    root = os.path.realpath(root)
    return os.path.realpath(path) == root or os.path.realpath(path).startswith(root + os.sep)


def _remove(path: str) -> None:
    if os.path.islink(path) or os.path.isfile(path):
        os.unlink(path)
    elif os.path.isdir(path):
        shutil.rmtree(path)


def _apply_layer(stream, prefix: str, dest: str) -> None:
    head = stream.read(4)
    if head[:4] == b"\x28\xb5\x2f\xfd":
        raise UserError("zstd-compressed layers are not supported; save the image with gzip layers "
                        "(skopeo copy --dest-compress-format gzip)")

    class _Prepend:
        def __init__(self, first, rest):
            self.first, self.rest = first, rest

        def read(self, n=-1):
            if self.first:
                if n < 0:
                    out, self.first = self.first + self.rest.read(), b""
                    return out
                out, self.first = self.first[:n], self.first[n:]
                return out + (self.rest.read(n - len(out)) if len(out) < n else b"")
            return self.rest.read(n)

    raw = _Prepend(head, stream)
    fileobj = gzip.GzipFile(fileobj=raw, mode="rb") if head[:2] == b"\x1f\x8b" else raw
    pre = prefix.strip("/")
    with tarfile.open(fileobj=fileobj, mode="r|") as layer:
        for m in layer:
            name = posixpath.normpath(m.name).lstrip("/")
            if name == ".." or name.startswith("../"):
                raise UserError(f"refusing path that leaves the image root: {m.name}")
            if name != pre and not name.startswith(pre + "/"):
                continue
            rel = name[len(pre):].lstrip("/")
            parts = rel.split("/") if rel else []
            base = parts[-1] if parts else ""
            parent = os.path.join(dest, *parts[:-1]) if parts else dest
            if base.startswith(".wh."):
                if not _inside(dest, parent):
                    raise UserError(f"refusing whiteout outside the payload: {m.name}")
                if base == ".wh..wh..opq":
                    if os.path.isdir(parent):
                        for child in os.listdir(parent):
                            _remove(os.path.join(parent, child))
                else:
                    target = os.path.join(parent, base[len(".wh."):])
                    if os.path.lexists(target):
                        _remove(target)
                continue
            target = os.path.join(dest, *parts) if parts else dest
            os.makedirs(parent, exist_ok=True)
            # A symlink planted by an earlier layer must not redirect writes outside the payload.
            if not _inside(dest, parent):
                raise UserError(f"refusing to write through a link that leaves the payload: {m.name}")
            if m.isdir():
                if os.path.lexists(target) and not os.path.isdir(target):
                    _remove(target)
                os.makedirs(target, exist_ok=True)
                os.chmod(target, (m.mode & 0o7777) | 0o700)
            elif m.isreg():
                if os.path.lexists(target):
                    _remove(target)
                with layer.extractfile(m) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
                os.chmod(target, (m.mode & 0o777) | 0o600)
            elif m.issym():
                link = m.linkname
                resolved = os.path.normpath(os.path.join(os.path.dirname(target), link))
                if os.path.isabs(link) or not _inside(dest, resolved):
                    raise UserError(f"refusing symlink that leaves the payload: {m.name} -> {link}")
                if os.path.lexists(target):
                    _remove(target)
                os.symlink(link, target)
            elif m.islnk():
                src_name = posixpath.normpath(m.linkname.lstrip("/"))
                if not src_name.startswith(pre + "/"):
                    raise UserError(f"refusing hard link to a file outside the payload: {m.name}")
                src = os.path.join(dest, *src_name[len(pre):].lstrip("/").split("/"))
                if not _inside(dest, src) or not os.path.isfile(src):
                    raise UserError(f"hard link target missing: {m.linkname}")
                if os.path.lexists(target):
                    _remove(target)
                shutil.copy2(src, target)
            # Devices, FIFOs and other special files are never part of a payload; skipped.
    stream.drain()


def extract(archive: str, prefix: str, dest: str) -> str:
    """Extract prefix from archive into dest (created; must not exist). Returns the manifest digest."""
    if os.path.lexists(dest):
        raise UserError(f"{dest} already exists")
    oci = OciArchive(archive)
    try:
        digest, manifest = oci.manifest()
        tmp = f"{dest}.tmp-{os.getpid()}"
        if os.path.lexists(tmp):
            shutil.rmtree(tmp)
        os.makedirs(tmp)
        try:
            found = False
            for layer in manifest.get("layers") or []:
                stream = oci.blob_stream(layer["digest"])
                _apply_layer(stream, prefix, tmp)
                if "sha256:" + stream.sha.hexdigest() != layer["digest"]:
                    raise UserError(f"layer {layer['digest']} does not match its digest (corrupted archive?)")
                found = found or bool(os.listdir(tmp))
            if not found:
                raise UserError(f"the image has nothing under /{prefix.strip('/')}")
            os.rename(tmp, dest)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        return digest
    finally:
        oci.close()


def archive_digest(archive: str) -> str:
    oci = OciArchive(archive)
    try:
        return oci.manifest()[0]
    finally:
        oci.close()


def _cmd_extract(args) -> int:
    """Extract into <cache>/<name>-<digest12>/ unless it is already there; print that path."""
    digest = archive_digest(args.archive)
    dest = os.path.join(args.cache, f"{args.name}-{digest.split(':', 1)[1][:12]}")
    if not os.path.isdir(dest):
        os.makedirs(args.cache, exist_ok=True)
        extract(args.archive, args.prefix, dest)
        with open(os.path.join(dest, ".image-digest"), "w", encoding="utf-8") as fh:
            fh.write(digest + "\n")
    print(dest)
    return 0


def _cmd_digest(args) -> int:
    print(archive_digest(args.archive))
    return 0


def register(sub) -> None:
    p = sub.add_parser("oci-extract", help="extract a directory from an OCI image archive (cached by digest)")
    p.add_argument("--archive", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--prefix", default="opt/rhcos-gpu-bench/payload")
    p.add_argument("--cache", required=True)
    p.set_defaults(func=_cmd_extract)
    p = sub.add_parser("oci-digest", help="manifest digest of the linux/amd64 image in an OCI archive")
    p.add_argument("--archive", required=True)
    p.set_defaults(func=_cmd_digest)
