"""Negatieve en positieve controles van de Custom App-ingangen."""

import contextlib
import io
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch
from uuid import uuid4

from deploy.allinone import healthcheck, storage, supervisor, terugval

ASSETS = Path(__file__).resolve().parents[2] / "infra/compose/config"


class HealthcheckTest(unittest.TestCase):
    def test_mislukte_wissel_stopt_voor_alle_proeven(self):
        with (
            patch.object(healthcheck, "drop_privileges", side_effect=OSError),
            patch.object(healthcheck, "healthy") as healthy,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(healthcheck.main([]), 1)
        healthy.assert_not_called()

    def test_gebruikt_nginx_api_en_verse_workerhartslag(self):
        with tempfile.TemporaryDirectory() as directory:
            alive = Path(directory) / "alive"
            alive.touch()
            with patch.object(healthcheck, "http_status", return_value=200) as probe:
                self.assertTrue(healthcheck.healthy(alive))
                self.assertEqual(probe.call_count, 2)
                os.utime(alive, (1, 1))
                self.assertFalse(healthcheck.healthy(alive))


class PsqlAntwoordTest(unittest.TestCase):
    def test_time_out_is_geen_antwoord_en_breekt_de_start_niet_af(self):
        with patch.object(supervisor.subprocess, "run", side_effect=supervisor.subprocess.TimeoutExpired("psql", 15)):
            self.assertIsNone(supervisor.psql_answer({}, "SELECT 1", "postgres"))

    def test_antwoord_alleen_bij_geslaagde_query(self):
        ok = SimpleNamespace(returncode=0, stdout=b"1\n")
        with patch.object(supervisor.subprocess, "run", return_value=ok):
            self.assertEqual(supervisor.psql_answer({}, "SELECT 1", "postgres"), b"1")
        with patch.object(supervisor.subprocess, "run", return_value=SimpleNamespace(returncode=2, stdout=b"1")):
            self.assertIsNone(supervisor.psql_answer({}, "SELECT 1", "postgres"))


class ZichtbareStartfoutTest(unittest.TestCase):
    """TrueNAS toont het log van een gestopte app niet: een mislukte start blijft als PID 1 nog 60 s staan."""

    def proef(self, uitkomst, pid=1):
        with (
            patch.object(supervisor, "main", side_effect=[uitkomst] if isinstance(uitkomst, Exception) else None,
                         return_value=uitkomst),
            patch.object(supervisor.runtime.os, "getpid", return_value=pid),
            patch.object(supervisor.runtime.signal, "signal"),
            patch.object(supervisor.runtime.time, "sleep") as sleep,
            contextlib.redirect_stderr(io.StringIO()) as log,
        ):
            return supervisor.start(), sleep, log.getvalue()

    def test_fout_wordt_gemeld_en_blijft_60_seconden_staan(self):
        code, sleep, log = self.proef(1)
        self.assertEqual(code, 1)
        sleep.assert_called_once_with(60)
        self.assertIn("stopt over 60 seconden", log)

    def test_onverwachte_fout_heeft_ook_een_nederlandse_regel(self):
        code, sleep, log = self.proef(RuntimeError("geheim"))
        self.assertEqual(code, 1)
        sleep.assert_called_once_with(60)
        self.assertIn("onverwachte fout (RuntimeError)", log)
        self.assertNotIn("geheim", log)

    def test_gewone_stop_en_geen_pid_1_wachten_niet(self):
        self.assertEqual(self.proef(0)[0], 0)
        self.proef(0)[1].assert_not_called()
        code, sleep, _ = self.proef(1, pid=7)
        self.assertEqual(code, 1)
        sleep.assert_not_called()


class OpslagTest(unittest.TestCase):
    def test_geheim_behoudt_bytes_na_herstart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "app-key"
            storage.create_once(path, b"eerste inhoud")
            storage.create_once(path, b"andere inhoud")
            self.assertEqual(path.read_bytes(), b"eerste inhoud")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_lege_bestaande_inhoud_wordt_geweigerd_en_behouden(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "app-key"
            storage.create_once(path, b"")
            with self.assertRaisesRegex(ValueError, "ongeldig"):
                storage.password(path)
            self.assertEqual(path.read_bytes(), b"")


class ZigbeeTest(unittest.TestCase):
    def existing_storage(self, data):
        storage.prepare_secrets(data)
        cluster = data / "postgres/data"
        cluster.mkdir()
        (cluster / "PG_VERSION").write_text("16\n")
        storage.finish_first_start(data)

    def test_offline_start_gebruikt_alleen_postgres_en_de_huidige_voorbereiding(self):
        receipt = str(uuid4())
        for resultaat, uitvoer in ((0, receipt), (2, receipt), (0, ""), (0, "ongeldig")):
            with self.subTest(exitcode=resultaat, uitvoer=uitvoer), tempfile.TemporaryDirectory() as directory:
                data = Path(directory)
                self.existing_storage(data)

                def voorbereiding(control, name, args, uitvoer=uitvoer, resultaat=resultaat):
                    if uitvoer:
                        print(f"Terugval-ID: {uitvoer}", file=control.fallback_output)
                    return resultaat

                with (
                    patch.object(supervisor, "DATA", data),
                    patch.object(supervisor, "drop_privileges"),
                    patch.object(supervisor, "transfer_ownership"),
                    patch.object(supervisor.signal, "signal"),
                    patch.object(supervisor.Supervisor, "database") as database,
                    patch.object(supervisor.Supervisor, "run", autospec=True, side_effect=voorbereiding) as run,
                    patch.object(supervisor.Supervisor, "shutdown") as shutdown,
                    patch.object(supervisor.Supervisor, "watch") as watch,
                    patch.object(supervisor, "Zigbee") as zigbee,
                    contextlib.redirect_stderr(io.StringIO()) as log,
                ):
                    code = terugval.main()
                database.assert_called_once_with()
                run.assert_called_once_with(ANY, "terugval", ["shc-api", "prepare-connector-fallback"])
                shutdown.assert_called_once_with()
                watch.assert_not_called()
                zigbee.assert_not_called()
                self.assertEqual(code == 0, resultaat == 0 and uitvoer == receipt)
                if code:
                    self.assertIn("oude worker blijft uit", log.getvalue())
                    self.assertNotIn("Terugval-ID:", log.getvalue())
                else:
                    self.assertIn(receipt, log.getvalue())

    def test_offline_start_weigert_lege_kopie(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(supervisor, "DATA", Path(directory)),
            patch.object(supervisor.signal, "signal"),
            patch.object(supervisor.Supervisor, "database") as database,
            contextlib.redirect_stderr(io.StringIO()) as log,
        ):
            self.assertNotEqual(terugval.main(), 0)
            self.assertEqual(list(Path(directory).iterdir()), [])
        database.assert_not_called()
        self.assertIn("oude worker blijft uit", log.getvalue())

    def start_proef(self, data, device, *, uid=0):
        system = SimpleNamespace(**{**vars(os), "geteuid": lambda: uid, "umask": Mock()})
        with (
            patch.object(supervisor, "DATA", data),
            patch.object(supervisor, "ZIGBEE", device),
            patch.object(supervisor, "os", system),
            patch.object(supervisor, "transfer_ownership"),
            patch.object(supervisor, "drop_privileges") as drop,
            patch.object(supervisor, "Zigbee") as zigbee,
            patch.object(supervisor.signal, "signal"),
            patch.object(supervisor.shutil, "which", return_value="pg_dump"),
            patch.object(supervisor, "prepare_web"),
            patch.object(storage, "ASSETS", ASSETS),
            patch.object(supervisor.Supervisor, "watch") as watch,
            contextlib.redirect_stderr(io.StringIO()) as log,
        ):
            self.assertEqual(supervisor.main(), 0, log.getvalue())
            drop.assert_called_once_with()
            self.assertIs(watch.call_args.args[-1], zigbee.return_value if zigbee.called else None)
            return zigbee.call_args.args[0] if zigbee.called else None, log.getvalue()

    def test_geen_tekenapparaat_is_stil(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()) as log:
            path = Path(directory) / "zigbee"
            self.assertIsNone(supervisor.zigbee_groups(path, root=True))
            path.touch()
            self.assertIsNone(supervisor.zigbee_groups(path, root=True))
            self.assertEqual(log.getvalue(), "")

    def test_extra_apparaatgroep_alleen_bij_rootstart_en_geen_groep_nul(self):
        path = Mock(spec=Path)
        path.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFCHR | 0o660, st_uid=0, st_gid=27)
        with contextlib.redirect_stderr(io.StringIO()), patch.object(supervisor.os, "access", return_value=False):
            self.assertEqual(supervisor.zigbee_groups(path, root=True), (27,))
            self.assertIsNone(supervisor.zigbee_groups(path, root=False))
            path.lstat.return_value.st_gid = 0
            self.assertIsNone(supervisor.zigbee_groups(path, root=True))

    def test_uit_en_zonder_leesrecht_starten_geen_zigbee_en_blijven_gezond(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            self.existing_storage(data)
            alive = data / "app/worker-alive"
            alive.touch()
            actual_health = healthcheck.healthy
            device = Mock(spec=Path)
            device.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFCHR | 0o660, st_uid=0, st_gid=0)
            with (
                patch.object(supervisor, "zigbee_bounding_set_empty", return_value=True),
                patch.object(os, "access", return_value=False),
                patch.object(healthcheck, "drop_privileges"),
                patch.object(healthcheck, "healthy", side_effect=lambda: actual_health(alive)),
                patch.object(healthcheck, "http_status", return_value=200),
            ):
                for path, uid in ((data / "afwezig", 0), (device, 0), (device, 568)):
                    with self.subTest(path=path, uid=uid):
                        groups, log = self.start_proef(data, path, uid=uid)
                        self.assertIsNone(groups)
                        self.assertFalse((data / "zigbee2mqtt").exists())
                        self.assertEqual(healthcheck.main([]), 0)
                        if path is device:
                            self.assertIn("kan het apparaat niet lezen en schrijven", log)
                        else:
                            self.assertEqual(log, "")

    def test_zigbee_configuratie_en_geheim_blijven_behouden_na_tweede_start(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            self.existing_storage(data)
            device = Mock(spec=Path)
            device.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFCHR | 0o660, st_uid=0, st_gid=27)
            path = data / "zigbee2mqtt"
            with patch.dict(os.environ, SHC_ZIGBEE_ADAPTER="ember"):
                self.assertEqual(self.start_proef(data, device), ((27,), ""))
            config = path / "configuration.yaml"
            network_key = b"[" + b", ".join([b"1"] * 16) + b"]"
            config.write_bytes(config.read_bytes().replace(b"network_key: GENERATE", b"network_key: " + network_key))
            before = {file.name: file.read_bytes() for file in path.iterdir()}
            with patch.dict(os.environ, SHC_ZIGBEE_ADAPTER="zstack"):
                self.assertEqual(self.start_proef(data, device), ((27,), ""))
            self.assertEqual({file.name: file.read_bytes() for file in path.iterdir()}, before)

    def test_crashende_zigbee_wacht_steeds_langer_en_healthcheck_blijft_groen(self):
        with tempfile.TemporaryDirectory() as directory:
            alive = Path(directory) / "alive"
            alive.touch()
            device = Mock(spec=Path)
            device.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFCHR | 0o666, st_uid=0, st_gid=0)
            self.assertEqual(supervisor.zigbee_groups(device, root=True), ())
            times = iter((0, 0.25, 2, 2.25, 2.5, 6, 6.5, 7, 14, 14.75, 15, 16))
            launches = []
            now = 0
            actual_health = healthcheck.healthy

            def clock():
                nonlocal now
                now = next(times)
                return now

            def start(*args, **kwargs):
                launches.append(now)
                return Mock(poll=Mock(return_value=1))

            with (
                patch.object(supervisor, "ZIGBEE", device),
                patch.object(os, "geteuid", return_value=568),
                patch.object(supervisor.time, "monotonic", side_effect=clock),
                patch.object(supervisor.select, "select", side_effect=[([], [], [])] * 12 + [([9], [], [])]),
                patch.object(os, "read", return_value=b""),
                patch.object(supervisor.subprocess, "Popen", side_effect=start),
                patch.object(supervisor, "stop_child"),
                patch.object(healthcheck, "drop_privileges"),
                patch.object(healthcheck, "healthy", side_effect=lambda: actual_health(alive)),
                patch.object(healthcheck, "http_status", return_value=200),
                contextlib.redirect_stderr(io.StringIO()) as log,
            ):
                supervisor.Zigbee.watch(9, enabled=True)
                self.assertEqual(healthcheck.main([]), 0)
            self.assertEqual(launches, [0, 2.25, 6.5, 15])
            self.assertEqual(log.getvalue().count("gestart als gebruiker 568"), 4)
            for delay in (2, 4, 8, 16):
                self.assertIn(f"Nieuwe poging over {delay} seconden.", log.getvalue())

    def test_ongeldige_adapter_stopt_zonder_invoer_te_loggen(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, SHC_ZIGBEE_ADAPTER="ongeldig"):
            with self.assertRaisesRegex(ValueError, "SHC_ZIGBEE_ADAPTER"):
                storage.prepare_zigbee(Path(directory))

    def test_broker_antwoordt_voor_zigbee_start(self):
        control = supervisor.Supervisor({})
        zigbee = Mock()
        with (
            patch.object(control, "database"),
            patch.object(control, "run", return_value=0),
            patch.object(control, "start") as start,
            patch.object(supervisor, "http_status", return_value=200),
            patch.object(supervisor, "ALIVE"),
            patch.object(supervisor, "broker_accepts", side_effect=lambda _: self.assertFalse(zigbee.enable.called)
                         or True),
        ):
            control.start_services(Path("nginx"), Path("mqtt"), "testwaarde", zigbee)
        self.assertEqual([c.args[0] for c in start.call_args_list], ["api", "worker", "nginx", "mosquitto"])
        zigbee.enable.assert_called_once_with(True)

    def test_nieuwer_schema_start_alleen_api_en_proxy(self):
        control = supervisor.Supervisor({})
        zigbee = Mock()
        with (
            patch.object(control, "database"),
            patch.object(control, "run", return_value=supervisor.SCHEMA_NIEUWER),
            patch.object(control, "start") as start,
            patch.object(supervisor, "ALIVE"),
            patch.object(supervisor, "http_status", return_value=200) as http,
        ):
            control.start_services(Path("nginx"), Path("mqtt"), "testwaarde", zigbee)
        http.assert_called_once_with(supervisor.RECOVERY)
        self.assertEqual([c.args[0] for c in start.call_args_list], ["api", "nginx"])
        zigbee.enable.assert_not_called()
