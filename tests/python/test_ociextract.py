"""benchlib/ociextract.py against OCI archives built here in the layout skopeo writes
(oci-layout, index.json, blobs/sha256/<hex>), with the member names and whiteout conventions of the
OCI image spec (image-layer.md)."""

import gzip
import hashlib
import io
import json
import os
import tarfile
import tempfile
import unittest

from benchlib import ociextract
from benchlib.errors import UserError

PAYLOAD = "opt/rhcos-gpu-bench/payload"


def _layer(entries: list, compress: bool = True) -> bytes:
    """entries: (name, kind, data) with kind file|dir|symlink|hardlink|exec."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, kind, data in entries:
            info = tarfile.TarInfo(name)
            if kind in ("file", "exec"):
                info.size = len(data)
                info.mode = 0o755 if kind == "exec" else 0o644
                tar.addfile(info, io.BytesIO(data))
            elif kind == "dir":
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tar.addfile(info)
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = data
                tar.addfile(info)
            elif kind == "hardlink":
                info.type = tarfile.LNKTYPE
                info.linkname = data
                tar.addfile(info)
    raw = buf.getvalue()
    return gzip.compress(raw) if compress else raw


def _digest(b: bytes) -> str:
    return "sha256:" + hashlib.sha256(b).hexdigest()


def _archive(path: str, layers: list, index: bool = False, tamper: bool = False) -> str:
    blobs = {}
    config = json.dumps({"architecture": "amd64", "os": "linux"}).encode()
    blobs[_digest(config)] = config
    descs = []
    for data in layers:
        blobs[_digest(data)] = data
        descs.append({"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", "digest": _digest(data), "size": len(data)})
    manifest = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                           "config": {"mediaType": "application/vnd.oci.image.config.v1+json",
                                      "digest": _digest(config), "size": len(config)},
                           "layers": descs}).encode()
    blobs[_digest(manifest)] = manifest
    top = {"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": _digest(manifest), "size": len(manifest)}
    if index:
        arm = json.dumps({"schemaVersion": 2, "layers": []}).encode()
        blobs[_digest(arm)] = arm
        idx = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json", "manifests": [
            {"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": _digest(arm), "size": len(arm),
             "platform": {"os": "linux", "architecture": "arm64"}},
            {**top, "platform": {"os": "linux", "architecture": "amd64"}}]}).encode()
        blobs[_digest(idx)] = idx
        top = {"mediaType": "application/vnd.oci.image.index.v1+json", "digest": _digest(idx), "size": len(idx)}
    with tarfile.open(path, "w") as tar:
        def add(name, data):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        add("oci-layout", b'{"imageLayoutVersion": "1.0.0"}')
        add("index.json", json.dumps({"schemaVersion": 2, "manifests": [top]}).encode())
        for d, data in blobs.items():
            if tamper and data == layers[0]:
                data = data[:-1] + bytes([data[-1] ^ 1])
            add("blobs/sha256/" + d.split(":", 1)[1], data)
    return path


class Extract(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.dest = os.path.join(self.tmp, "out")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp)

    def _path(self):
        return os.path.join(self.tmp, "img.oci.tar")

    def test_extracts_only_the_payload_with_modes(self):
        layers = [
            _layer([("usr/bin/ls", "exec", b"not ours"), ("opt/", "dir", None)]),
            _layer([(f"./{PAYLOAD}/", "dir", None), (f"./{PAYLOAD}/bin/", "dir", None),
                    (f"./{PAYLOAD}/bin/gpu_burn", "exec", b"ELF"), (f"./{PAYLOAD}/VERSION.json", "file", b"{}"),
                    (f"./{PAYLOAD}/lib/libcudart.so.12.9", "file", b"so"),
                    (f"./{PAYLOAD}/lib/libcudart.so.12", "symlink", "libcudart.so.12.9")]),
        ]
        digest = ociextract.extract(_archive(self._path(), layers), PAYLOAD, self.dest)
        self.assertTrue(digest.startswith("sha256:"))
        self.assertEqual(sorted(os.listdir(self.dest)), ["VERSION.json", "bin", "lib"])
        self.assertTrue(os.access(os.path.join(self.dest, "bin", "gpu_burn"), os.X_OK))
        self.assertEqual(os.readlink(os.path.join(self.dest, "lib", "libcudart.so.12")), "libcudart.so.12.9")
        self.assertFalse(os.path.exists(os.path.join(self.dest, "usr")))

    def test_whiteouts_between_layers(self):
        layers = [
            _layer([(f"{PAYLOAD}/bin/old", "file", b"1"), (f"{PAYLOAD}/bin/keep", "file", b"2"),
                    (f"{PAYLOAD}/doc/a", "file", b"a"), (f"{PAYLOAD}/doc/b", "file", b"b")]),
            _layer([(f"{PAYLOAD}/bin/.wh.old", "file", b""), (f"{PAYLOAD}/doc/.wh..wh..opq", "file", b""),
                    (f"{PAYLOAD}/doc/c", "file", b"c")]),
        ]
        ociextract.extract(_archive(self._path(), layers), PAYLOAD, self.dest)
        self.assertEqual(sorted(os.listdir(os.path.join(self.dest, "bin"))), ["keep"])
        self.assertEqual(sorted(os.listdir(os.path.join(self.dest, "doc"))), ["c"])

    def test_picks_amd64_from_an_index(self):
        layers = [_layer([(f"{PAYLOAD}/bin/x", "file", b"x")])]
        ociextract.extract(_archive(self._path(), layers, index=True), PAYLOAD, self.dest)
        self.assertTrue(os.path.isfile(os.path.join(self.dest, "bin", "x")))

    def test_corrupted_layer_is_detected_and_nothing_is_left(self):
        layers = [_layer([(f"{PAYLOAD}/bin/x", "file", b"x" * 1000)], compress=False)]
        with self.assertRaises(UserError):
            ociextract.extract(_archive(self._path(), layers, tamper=True), PAYLOAD, self.dest)
        self.assertEqual(os.listdir(self.tmp), ["img.oci.tar"])

    def test_refuses_links_that_leave_the_payload(self):
        for entry in [(f"{PAYLOAD}/lib/evil", "symlink", "/etc/passwd"),
                      (f"{PAYLOAD}/lib/evil", "symlink", "../../../../etc"),
                      (f"{PAYLOAD}/lib/evil", "hardlink", "etc/shadow")]:
            with self.subTest(entry=entry):
                layers = [_layer([(f"{PAYLOAD}/bin/x", "file", b"x"), entry])]
                with self.assertRaises(UserError):
                    ociextract.extract(_archive(self._path(), layers), PAYLOAD, self.dest)
                self.assertFalse(os.path.exists(self.dest))

    def test_refuses_parent_traversal(self):
        layers = [_layer([("../outside", "file", b"x")])]
        with self.assertRaises(UserError):
            ociextract.extract(_archive(self._path(), layers), PAYLOAD, self.dest)

    def test_hard_link_inside_the_payload_is_copied(self):
        layers = [_layer([(f"{PAYLOAD}/bin/a", "exec", b"A"), (f"{PAYLOAD}/bin/b", "hardlink", f"{PAYLOAD}/bin/a")])]
        ociextract.extract(_archive(self._path(), layers), PAYLOAD, self.dest)
        with open(os.path.join(self.dest, "bin", "b"), "rb") as fh:
            self.assertEqual(fh.read(), b"A")

    def test_zstd_layers_are_refused_with_a_hint(self):
        layers = [b"\x28\xb5\x2f\xfd" + b"\x00" * 16]
        with self.assertRaises(UserError) as ctx:
            ociextract.extract(_archive(self._path(), layers), PAYLOAD, self.dest)
        self.assertIn("gzip", str(ctx.exception))

    def test_image_without_the_payload(self):
        layers = [_layer([("usr/bin/ls", "file", b"x")])]
        with self.assertRaises(UserError):
            ociextract.extract(_archive(self._path(), layers), PAYLOAD, self.dest)

    def test_not_an_oci_archive(self):
        p = os.path.join(self.tmp, "x.tar")
        with tarfile.open(p, "w"):
            pass
        with self.assertRaises(UserError):
            ociextract.archive_digest(p)


if __name__ == "__main__":
    unittest.main()
