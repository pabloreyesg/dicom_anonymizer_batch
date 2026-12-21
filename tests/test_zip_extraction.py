"""
Pruebas de extracción de ZIP (se ejecutan en CI en Linux y Windows antes de compilar).

    python -m unittest discover -s tests -v

Usan el DICOM de ejemplo que trae pydicom (CT_small.dcm); no requieren datos reales.
"""
import io
import os
import sys
import shutil
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), os.pardir))

import anonymizerbatch as app  # noqa: E402
from pydicom.data import get_testdata_file  # noqa: E402

RAW = open(get_testdata_file("CT_small.dcm"), "rb").read()


class _NoSeek(io.RawIOBase):
    """Destino no 'seekable': obliga a zipfile a escribir como un PACS en streaming."""
    def __init__(self):
        self.buf = bytearray()

    def writable(self):
        return True

    def write(self, b):
        self.buf += b
        return len(b)


def _streamed_zip(n_images=5, with_dicomdir=True):
    w = _NoSeek()
    with zipfile.ZipFile(w, "w", zipfile.ZIP_DEFLATED) as z:
        for i in range(n_images):
            z.writestr(f"SUBJ/S1/IM{i}.dcm", RAW)
        if with_dicomdir:
            z.writestr("SUBJ/DICOMDIR", RAW)
    return bytes(w.buf)


class ZipExtractionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.dest = os.path.join(self.tmp, "out")
        os.makedirs(self.dest)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, name, data):
        p = os.path.join(self.tmp, name)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def _zip(self, name, entries):
        p = os.path.join(self.tmp, name)
        with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as z:
            for arc, data in entries:
                z.writestr(arc, data)
        return p

    def _files(self):
        return sorted(os.path.relpath(os.path.join(r, f), self.dest).replace(os.sep, "/")
                      for r, _, fs in os.walk(self.dest) for f in fs)

    # ── ZIP normales ────────────────────────────────────────────────
    def test_normal_zip(self):
        app.extract_archive(self._zip("a.zip", [("S/S1/IM1.dcm", RAW)]), self.dest)
        self.assertEqual(self._files(), ["S/S1/IM1.dcm"])

    def test_macos_junk_is_skipped(self):
        p = self._zip("mac.zip", [("S/IM1.dcm", RAW), ("__MACOSX/S/._IM1.dcm", b"x"),
                                  ("S/.DS_Store", b"x")])
        app.extract_archive(p, self.dest)
        self.assertEqual(self._files(), ["S/IM1.dcm"])

    def test_backslash_paths_become_folders(self):
        app.extract_archive(self._zip("b.zip", [("S\\S1\\IM1", RAW)]), self.dest)
        self.assertEqual(self._files(), ["S/S1/IM1"])

    def test_zip_slip_is_rejected(self):
        p = self._zip("evil.zip", [("../../evil.dcm", RAW)])
        with self.assertRaises(RuntimeError):
            app.extract_archive(p, self.dest)

    def test_nested_zip(self):
        inner = io.BytesIO()
        with zipfile.ZipFile(inner, "w") as z:
            z.writestr("S1/IM1.dcm", RAW)
        app.extract_archive(self._zip("n.zip", [("study.zip", inner.getvalue())]), self.dest)
        app.extract_nested_archives(self.dest)
        self.assertEqual(self._files(), ["study/S1/IM1.dcm"])

    # ── ZIP en streaming sin índice final (exportaciones de PACS) ──
    def test_streamed_zip_without_index_complete(self):
        b = _streamed_zip()
        p = self._write("s.zip", b[:b.find(b"PK\x01\x02")])
        app.extract_archive(p, self.dest)
        self.assertEqual(len(self._files()), 6)

    def test_streamed_zip_cut_at_dicomdir_is_accepted(self):
        b = _streamed_zip()
        cd = b.find(b"PK\x01\x02")
        dd = b.rfind(b"PK\x03\x04", 0, cd)
        p = self._write("s.zip", b[:dd + 30 + len("SUBJ/DICOMDIR")])
        app.extract_archive(p, self.dest)
        self.assertEqual(self._files(), [f"SUBJ/S1/IM{i}.dcm" for i in range(5)])
        for f in self._files():
            with open(os.path.join(self.dest, f), "rb") as fh:
                self.assertEqual(fh.read(), RAW)

    def test_streamed_zip_cut_inside_image_is_rejected(self):
        b = _streamed_zip(with_dicomdir=False)
        cd = b.find(b"PK\x01\x02")
        last = b.rfind(b"PK\x03\x04", 0, cd)
        p = self._write("s.zip", b[:last + 500])
        with self.assertRaisesRegex(RuntimeError, "INCOMPLETO"):
            app.extract_archive(p, self.dest)

    def test_streamed_zip_corrupted_is_rejected(self):
        b = bytearray(_streamed_zip())
        b[200] ^= 0xFF
        p = self._write("s.zip", bytes(b[:b.find(b"PK\x01\x02")]))
        with self.assertRaises(RuntimeError):
            app.extract_archive(p, self.dest)

    def test_empty_zip_is_rejected(self):
        with self.assertRaises(Exception):
            app.extract_archive(self._write("e.zip", b""), self.dest)


class AnonymizationTests(unittest.TestCase):
    def test_no_preamble_dicom_is_anonymized(self):
        import pydicom
        tmp = tempfile.mkdtemp()
        try:
            src, out = os.path.join(tmp, "in"), os.path.join(tmp, "out")
            os.makedirs(src)
            ds = pydicom.dcmread(get_testdata_file("CT_small.dcm"))
            ds.preamble = None
            ds.save_as(os.path.join(src, "IM1"), enforce_file_format=False)
            status, msg = app._anon_worker(
                (os.path.join(src, "IM1"), src, out, "SUB-001", frozenset()))
            self.assertEqual(status, "ok", msg)
            res = pydicom.dcmread(os.path.join(out, "IM1"), force=True)
            self.assertEqual(str(res.PatientName), "SUB-001")
            self.assertEqual(res.PatientID, "SUB-001")
            self.assertEqual(res.SOPInstanceUID, ds.SOPInstanceUID)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
