"""Vast startpad shc_allinone.start: zelfde naam over versies, zelfde binding als de workerhash (CUSTOM_APP.md)."""

import contextlib
import io
import os
import runpy
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from deploy.allinone import supervisor

ROOT = Path(__file__).resolve().parents[2]
A, B = "a" * 64, "b" * 64


class VersiebewakingTest(unittest.TestCase):
    def check(self, vorige, eigen):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "softwareversie"
            if vorige is not None:
                path.write_text(vorige + "\n")
            try:
                supervisor.bewaak_versie(path, eigen)
            except supervisor.StartFout as error:
                return str(error)
            return None

    def test_toegestaan(self):
        for vorige, eigen in ((None, f"0.3.3 {A}"), (f"0.3.3 {A}", f"0.3.3 {A}"), (f"0.3.3 {A}", f"0.3.4 {B}"),
                              (f"0.3.9 {A}", f"0.10.0 {B}"), (f"0.3.3-rc1 {A}", f"0.3.4 {B}")):
            with self.subTest(vorige=vorige, eigen=eigen):
                self.assertIsNone(self.check(vorige, eigen))

    def test_oudere_of_andere_build_wordt_geweigerd(self):
        for vorige, eigen in ((f"0.3.4 {B}", f"0.3.3 {A}"), (f"0.3.3 {B}", f"0.3.3 {A}"),
                              (f"0.10.0 {B}", f"0.9.9 {A}"), ("onzin", f"0.3.3 {A}"), (f"0.3.4 {B}", None)):
            with self.subTest(vorige=vorige, eigen=eigen):
                message = self.check(vorige, eigen)
                self.assertIsNotNone(message)
                if eigen:
                    self.assertIn("terugvalprocedure", message)

    def test_symlink_wordt_niet_gevolgd(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "elders"
            target.write_text(f"0.3.3 {A}\n")
            (Path(d) / "softwareversie").symlink_to(target)
            with self.assertRaises(OSError):
                supervisor.bewaak_versie(Path(d) / "softwareversie", f"0.3.3 {A}")

    def test_vastleggen_is_atomair_en_prive(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "softwareversie"
            old = os.umask(0o077)
            try:
                supervisor.leg_software_vast(path, f"0.3.3 {A}")
                supervisor.leg_software_vast(path, f"0.3.4 {B}")
            finally:
                os.umask(old)
            self.assertEqual(path.read_text(), f"0.3.4 {B}\n")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual([p.name for p in Path(d).iterdir()], ["softwareversie"])
            supervisor.leg_software_vast(path, None)  # buiten de image: niets vastleggen
            self.assertEqual(path.read_text(), f"0.3.4 {B}\n")


class StartpadTest(unittest.TestCase):
    def test_vaste_module_start_met_versiebewaking(self):
        with patch.object(supervisor, "start", return_value=0) as start, self.assertRaises(SystemExit):
            runpy.run_module("deploy.allinone.start", run_name="__main__")
        start.assert_called_once_with(versiebewaking=True)

    def test_weigering_gebeurt_voor_eigenaar_en_acl_worden_aangeraakt(self):
        with tempfile.TemporaryDirectory() as d, contextlib.ExitStack() as stack:
            data = Path(d)
            (data / "app").mkdir()
            (data / "app/softwareversie").write_text(f"0.3.4 {B}\n")
            system = SimpleNamespace(**{**vars(os), "geteuid": lambda: 0, "umask": lambda _mask: 0})
            stack.enter_context(patch.object(supervisor, "DATA", data))
            stack.enter_context(patch.object(supervisor, "os", system))
            stack.enter_context(patch.object(supervisor, "check_layout", return_value=False))
            stack.enter_context(patch.object(supervisor, "eigen_software", return_value=f"0.3.3 {A}"))
            stack.enter_context(patch.object(supervisor.signal, "signal"))
            stack.enter_context(patch.object(supervisor, "zigbee_groups", return_value=None))
            stack.enter_context(patch.object(supervisor, "drop_privileges"))
            stack.enter_context(patch.object(supervisor.shutil, "which", return_value=None))
            chown = stack.enter_context(patch.object(supervisor, "transfer_ownership"))
            strip = stack.enter_context(patch.object(supervisor, "strip_acls"))
            log = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            self.assertEqual(supervisor.main(versiebewaking=True), 1)
            chown.assert_not_called()
            strip.assert_not_called()
            self.assertIn("draaide al met software 0.3.4", log.getvalue())
            # Het oude startpad (start_<hash> → supervisor.py) blijft werken zonder deze bewaking.
            self.assertEqual(supervisor.main(versiebewaking=False), 1)
            chown.assert_called_once()

    def test_image_legt_de_softwareversie_vast_en_houdt_het_oude_startpad(self):
        dockerfile = (ROOT / "deploy/allinone/Dockerfile").read_text()
        self.assertIn('ln -s supervisor.py "/opt/venv/lib/python3.12/site-packages/shc_allinone/${module##*.}.py"',
                      dockerfile)
        self.assertIn('"$(cat /app/VERSION)" "${module##*_}" > /opt/shc/software', dockerfile)
        self.assertLess(dockerfile.index("COPY VERSION /app/VERSION"), dockerfile.index("/opt/shc/software"))
        self.assertEqual(supervisor.SOFTWARE, Path("/opt/shc/software"))


if __name__ == "__main__":
    unittest.main()
