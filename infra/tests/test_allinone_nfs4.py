"""Rechten van de geheimen op een nagebootste TrueNAS-dataset met NFSv4-ACL (Sim-getest, geen echte ZFS).

De nabootsing volgt truenas/zfs (zpl_xattr.c: system.nfs4_acl_xdr, lege waarde = zfs_stripacl; zfs_acl.c:
overerving met aclinherit passthrough, acl_trivial_access_masks; zfs_vnops_os.c: aclmode restricted weigert
chmod bij een niet-triviale ACL; volgens het besluit van 2026-11-30 weigert TrueNAS dan ook setacl, dus Strip ACL
vanuit de app, met EPERM) en de middleware (preset Apps: NFS4_RESTRICTED met builtin_users en
builtin_administrators, plus gebruiker 568 MODIFY, alles overerfbaar)."""

import contextlib
import errno
import io
import os
import stat
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from deploy.allinone import storage, supervisor

FULL, MODIFY, READ = 0x1F01FF, 0x1301BF, 0x120089
INHERIT, INHERIT_ONLY, GROUP, INHERITED = 0x03, 0x08, 0x40, 0x80
OWNER, GROUP_AT, EVERYONE = 1, 2, 3
APP = os.geteuid()  # staat in deze proef voor de app-gebruiker 568


def ace(who, mask, flags=0, *, special=False, kind=0):
    return kind, flags, int(special), mask, who


def xdr(entries):
    return struct.pack(">II", 0, len(entries)) + b"".join(struct.pack(">5I", *e) for e in entries)


def preset_apps(flags=INHERIT):
    return [
        ace(OWNER, FULL, flags, special=True),
        ace(GROUP_AT, MODIFY, flags | GROUP, special=True),
        ace(545, MODIFY, flags | GROUP),  # builtin_users
        ace(544, FULL, flags | GROUP),  # builtin_administrators
        ace(APP, MODIFY, flags),
    ]


def trivial(mode, isdir):
    def bits(part, base):
        part &= 7
        mask = base
        if part & 4:
            mask |= 0x01
        if part & 2:
            mask |= 0x06 | (0x40 if isdir else 0)
        if part & 1:
            mask |= 0x20
        return mask

    return [
        ace(OWNER, bits(mode >> 6, 0x1E0198), special=True),
        ace(GROUP_AT, bits(mode >> 3, 0x120088), GROUP, special=True),
        ace(EVERYONE, bits(mode, 0x120088), special=True),
    ]


class NagebootsteZfs:
    """ACL per inode; None is triviaal (volgt de modus). Overerving bij het eerste gebruik van een nieuw inode."""

    def __init__(self, *, restricted=True):
        self.acls = {}
        self.restricted = restricted
        self.chmod, self.fchmod = os.chmod, os.fchmod

    @staticmethod
    def info(target):
        return os.fstat(target) if isinstance(target, int) else os.stat(target, follow_symlinks=False)

    def set(self, path, entries):
        info = self.info(path)
        self.acls[(info.st_dev, info.st_ino)] = entries

    def entries(self, target):
        info = self.info(target)
        key = (info.st_dev, info.st_ino)
        if key not in self.acls:
            path = Path(os.readlink(f"/proc/self/fd/{target}")) if isinstance(target, int) else Path(target)
            parent = self.entries(str(path.parent)) if path != path.parent else None
            isdir = stat.S_ISDIR(info.st_mode)
            inherited = [
                (kind, (flags & ~0x0F if not isdir else flags & ~INHERIT_ONLY) | INHERITED, special, mask, who)
                for kind, flags, special, mask, who in (parent or [])
                if flags & (0x02 if isdir else 0x01)
            ]
            self.acls[key] = inherited or None
        return self.acls[key]

    def getxattr(self, target, name, **_):
        assert name == storage.NFS4_ACL
        info = self.info(target)
        return xdr(self.entries(target) or trivial(stat.S_IMODE(info.st_mode), stat.S_ISDIR(info.st_mode)))

    def setxattr(self, target, name, value, *_args, **_):
        assert (name, value) == (storage.NFS4_ACL, b"")
        if self.restricted and self.entries(target):
            raise PermissionError(errno.EPERM, "Operation not permitted")
        info = self.info(target)
        self.acls[(info.st_dev, info.st_ino)] = None

    def guard(self, real):
        def wrapper(target, mode, **kwargs):
            if self.restricted and self.entries(target):
                raise PermissionError(errno.EPERM, "aclmode restricted")
            return real(target, mode, **kwargs)
        return wrapper

    @contextlib.contextmanager
    def actief(self):
        with (
            patch.object(os, "getxattr", self.getxattr),
            patch.object(os, "setxattr", self.setxattr),
            patch.object(os, "chmod", self.guard(self.chmod)),
            patch.object(os, "fchmod", self.guard(self.fchmod)),
        ):
            yield self


def first_start(data, *, root):
    """Startvolgorde van supervisor.main tot en met de geheimen; transfer_ownership is hier niet nodig."""
    messages = storage.strip_acls(data) if root else []
    storage.prepare_secrets(data)
    return messages


class PresetAppsTest(unittest.TestCase):
    def test_eerste_start_als_root_herstelt_de_overerving_en_maakt_een_prive_sleutel(self):
        # aclmode passthrough: de app mag de ACL zelf terugbrengen (restricted: zie DrieSituatiesTest).
        for restricted in (False,):
            with self.subTest(restricted=restricted), tempfile.TemporaryDirectory() as d, \
                    NagebootsteZfs(restricted=restricted).actief() as zfs:
                data = Path(d)
                zfs.set(data, preset_apps())
                messages = first_start(data, root=True)
                self.assertTrue(any(str(data) in m and "Unix-modus" in m for m in messages), messages)
                key = data / "secrets/app-key"
                self.assertIsNone(zfs.entries(str(key)))
                self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)
                self.assertTrue(storage.password(key))

    def test_bestaande_sleutel_van_de_mislukte_start_wordt_als_root_hersteld_en_behouden(self):
        with tempfile.TemporaryDirectory() as d, NagebootsteZfs().actief() as zfs:
            data = Path(d)
            zfs.set(data, preset_apps())
            # Zoals 0.3.1: kernmappen en app-key aangemaakt en geërfd (passthrough: chmod 0700 lukte), daarna geweigerd.
            zfs.restricted = False
            with self.assertRaisesRegex(storage.RechtenFout,
                                        r"secrets/app-key zijn ongeldig \(eigenaar .*\): de NFSv4-ACL geeft group@"):
                first_start(data, root=False)
            key = data / "secrets/app-key"
            original = key.read_bytes()
            self.assertTrue(zfs.entries(str(key)))
            messages = first_start(data, root=True)
            self.assertTrue(any("secrets/app-key" in m for m in messages), messages)
            self.assertEqual(key.read_bytes(), original)
            self.assertTrue((data / "secrets/mqtt-shc").is_file())

    def test_zonder_root_noemt_de_weigering_pad_en_herstelstap(self):
        cases = ((True, r"De map .*/postgres kan niet op modus 0700 worden gezet \(eigenaar \d+:\d+, modus 0700, "
                        r"errno EPERM: .*\): .*group@ \(masker 0x1301bf\), groep 545 \(masker 0x1301bf\)"),
                 (False, r"De bestandsrechten van .*/secrets/app-key zijn ongeldig \(eigenaar \d+:\d+, modus"))
        for restricted, expected in cases:
            with self.subTest(restricted=restricted), tempfile.TemporaryDirectory() as d, \
                    NagebootsteZfs(restricted=restricted).actief() as zfs:
                data = Path(d)
                zfs.set(data, preset_apps())
                with self.assertRaisesRegex(ValueError, expected) as caught:
                    first_start(data, root=False)
                for step in ("568:568", "0600", "Strip ACL (recursief) op de dataset", "zonder Custom User",
                             "builtin_administrators"):
                    self.assertIn(step, str(caught.exception))

    def test_ingekorte_acl_blijft_staan_en_wordt_geaccepteerd(self):
        with tempfile.TemporaryDirectory() as d, NagebootsteZfs().actief() as zfs:
            data = Path(d)
            short = [ace(OWNER, FULL, INHERIT, special=True), ace(APP, MODIFY, INHERIT)]
            zfs.set(data, short)
            self.assertEqual(first_start(data, root=True), [])
            key = data / "secrets/app-key"
            self.assertEqual([e[4] for e in zfs.entries(str(key))], [OWNER, APP])
            self.assertTrue(storage.password(key))

    def test_strip_acl_daalt_niet_af_in_een_geneste_mount(self):
        with tempfile.TemporaryDirectory() as d, NagebootsteZfs().actief() as zfs:
            data = Path(d)
            for name in ("backups", "secrets"):
                (data / name).mkdir()
            (data / "secrets/app-key").write_text("k" * 40)
            nested = {os.stat(data / name).st_ino for name in ("backups", "secrets", "secrets/app-key")}
            for name in ("backups", "secrets/app-key"):
                zfs.set(data / name, preset_apps())
                info = os.stat(data / name)
                zfs.acls[(info.st_dev + 1, info.st_ino)] = preset_apps()  # dezelfde ACL onder het nagebootste st_dev
            real = os.fstat

            def fstat(fd):
                info = real(fd)  # Nagebootst: backups en secrets zijn wortels van een andere dataset.
                if info.st_ino not in nested:
                    return info
                return os.stat_result((info.st_mode, info.st_ino, info.st_dev + 1, *info[3:10]))

            with patch.object(os, "fstat", fstat):
                messages = storage.strip_acls(data)
            self.assertFalse(any("backups" in m or "app-key" in m for m in messages), messages)
            self.assertTrue(zfs.entries(str(data / "backups")))
            self.assertTrue(zfs.entries(str(data / "secrets/app-key")))

    def test_strip_acl_laat_0600_en_0700_toe(self):
        for mode in (0o600, 0o700, 0o400):
            with self.subTest(mode=oct(mode)), tempfile.TemporaryDirectory() as d, NagebootsteZfs().actief():
                key = Path(d) / "app-key"
                storage.create_once(key, b"x" * 40 + b"\n")
                os.chmod(key, mode)
                self.assertEqual(storage.password(key), "x" * 40)


class AclRegelsTest(unittest.TestCase):
    def check(self, entries, mode=0o600):
        with tempfile.TemporaryDirectory() as d, NagebootsteZfs().actief() as zfs:
            key = Path(d) / "app-key"
            storage.create_once(key, b"y" * 40 + b"\n")
            os.chmod(key, mode)
            if entries is not None:
                zfs.set(key, entries)
            try:
                storage.password(key)
            except ValueError as error:
                return str(error)
            return None

    def test_toegestane_partijen(self):
        allowed = {
            "eigenaar": [ace(OWNER, FULL, special=True)],
            "app-gebruiker als benoemde gebruiker": [ace(APP, MODIFY)],
            "root": [ace(OWNER, FULL, special=True), ace(0, FULL)],
            "builtin_administrators": [ace(OWNER, FULL, special=True), ace(544, FULL, GROUP)],
            "alleen metadata voor anderen": [ace(OWNER, FULL, special=True), ace(EVERYONE, 0x120088, special=True)],
            "DENY beperkt alleen": [ace(EVERYONE, FULL, special=True, kind=1), ace(OWNER, FULL, special=True)],
        }
        for name, entries in allowed.items():
            with self.subTest(name):
                self.assertIsNone(self.check(entries))

    def test_alleen_overerven_geldt_alleen_op_een_map_niet(self):
        # zfs_zaccess_aces_check slaat INHERIT_ONLY alleen bij mappen over; op een bestand geldt de regel wel.
        entries = [ace(OWNER, FULL, special=True), ace(EVERYONE, READ, 0x01 | INHERIT_ONLY, special=True)]
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(storage.acl_refusal(xdr(entries), os.stat(d)))
        for who, special, party in ((EVERYONE, True, "everyone@"), (1001, False, "gebruiker 1001")):
            with self.subTest(party):
                rule = ace(who, READ, 0x01 | INHERIT_ONLY, special=special)
                self.assertIn(party, self.check([ace(OWNER, FULL, special=True), rule]))

    def test_audit_alarm_en_onbekende_typen_of_vlaggen_worden_geweigerd(self):
        # Elk geldig type behalve DENY telt in zfs_zaccess_aces_check als toestaan, dus ook AUDIT (2) en ALARM (3).
        owner = ace(OWNER, FULL, special=True)
        refused = {
            "everyone@ AUDIT": ([owner, ace(EVERYONE, READ, special=True, kind=2)], "everyone@"),
            "everyone@ ALARM": ([owner, ace(EVERYONE, READ, special=True, kind=3)], "everyone@"),
            "gebruiker 1001 AUDIT": ([owner, ace(1001, READ, kind=2)], "gebruiker 1001"),
            "onbekend type 5": ([owner, ace(OWNER, READ, special=True, kind=5)], "onbekend"),
            "onbekende vlag": ([owner, ace(OWNER, READ, 0x100, special=True)], "onbekend"),
            "onbekende iflag": ([owner, ace(OWNER, READ, special=2)], "onbekend"),
        }
        for name, (entries, party) in refused.items():
            with self.subTest(name):
                self.assertIn(party, self.check(entries) or "")

    def test_negatieve_gevallen_worden_geweigerd_met_herstelstap(self):
        refused = {
            "everyone@ leest": ([ace(OWNER, FULL, special=True), ace(EVERYONE, READ, special=True)], "everyone@"),
            "vreemde gebruiker leest": ([ace(OWNER, FULL, special=True), ace(1001, READ)], "gebruiker 1001"),
            "builtin_users": ([ace(OWNER, FULL, special=True), ace(545, MODIFY, GROUP)], "groep 545"),
            "group@ leest": ([ace(OWNER, FULL, special=True), ace(GROUP_AT, READ, GROUP, special=True)], "group@"),
            "preset Apps geërfd": (preset_apps(INHERITED), "group@"),
            "onbekende partij": ([ace(9, READ, special=True)], "onbekende speciale partij"),
        }
        for name, (entries, party) in refused.items():
            with self.subTest(name):
                message = self.check(entries)
                self.assertIsNotNone(message)
                self.assertIn(party, message)
                self.assertIn("Strip ACL", message)
        with self.subTest("onleesbare ACL"), patch.object(storage, "acl_entries", side_effect=ValueError):
            self.assertIn("onleesbaar", self.check(None))

    def test_posix_zonder_nfs4_acl_kijkt_naar_de_modus(self):
        with tempfile.TemporaryDirectory() as d:
            key = Path(d) / "app-key"
            storage.create_once(key, b"z" * 40 + b"\n")
            for mode in (0o600, 0o700):
                os.chmod(key, mode)
                self.assertEqual(storage.password(key), "z" * 40)
            os.chmod(key, 0o640)
            with self.assertRaisesRegex(
                storage.RechtenFout, r"app-key zijn ongeldig \(eigenaar \d+:\d+, modus 0640\): modus 0640 .*Strip ACL",
            ):
                storage.password(key)
            self.assertEqual(storage.strip_acls(Path(d)), [])
            self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o640)

    def test_vreemde_eigenaar_wordt_geweigerd(self):
        with tempfile.TemporaryDirectory() as d, patch.object(os, "geteuid", return_value=APP + 1):
            key = Path(d) / "app-key"
            key.write_text("w" * 40)
            os.chmod(key, 0o600)
            with self.assertRaisesRegex(ValueError, rf"eigenaar is {APP} in plaats van {APP + 1}"):
                storage.password(key)


class DrieSituatiesTest(unittest.TestCase):
    """Besluit 2026-11-30, punt 5: preset Apps met aclmode restricted (chmod en setacl EPERM), als root."""

    def test_verse_preset_apps_weigert_met_pad_eigenaar_modus_regels_errno_en_herstelstap(self):
        with tempfile.TemporaryDirectory() as d, NagebootsteZfs(restricted=True).actief() as zfs:
            data = Path(d)
            zfs.set(data, preset_apps())
            with self.assertRaises(storage.RechtenFout) as caught:
                first_start(data, root=True)
            message = str(caught.exception)
            for part in (f"De NFSv4-ACL van {data} kan niet worden aangescherpt", f"eigenaar {os.getuid()}:",
                         "modus 0", "errno EPERM", "group@ (masker 0x1301bf)", "groep 545 (masker 0x1301bf)",
                         "deze regels moeten weg", "Strip ACL (recursief) op de dataset"):
                self.assertIn(part, message)
            self.assertNotIn("544", message.split("Herstel:")[0])  # builtin_administrators mag blijven
            self.assertEqual(list(data.iterdir()), [])  # niets aangemaakt

    def test_na_strip_acl_start_de_app_en_maakt_een_prive_sleutel(self):
        with tempfile.TemporaryDirectory() as d, NagebootsteZfs(restricted=True).actief() as zfs:
            data = Path(d)
            zfs.set(data, None)  # TrueNAS Strip ACL: triviaal, modus van de preset
            os.chmod(data, 0o770)  # noqa: S103 - modus van de preset na Strip ACL
            self.assertEqual(first_start(data, root=True), [])
            key = data / "secrets/app-key"
            self.assertIsNone(zfs.entries(str(key)))
            self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE((data / "secrets").stat().st_mode), 0o700)
            self.assertTrue(storage.password(key))

    def test_preset_met_alleen_toegestane_regels_wordt_geaccepteerd(self):
        with tempfile.TemporaryDirectory() as d, NagebootsteZfs(restricted=True).actief() as zfs:
            data = Path(d)
            zfs.set(data, [e for e in preset_apps() if e[4] not in (GROUP_AT, 545)])
            self.assertEqual(first_start(data, root=True), [])
            key = data / "secrets/app-key"
            self.assertEqual([e[4] for e in zfs.entries(str(key))], [OWNER, 544, APP])
            self.assertTrue(storage.password(key))
            self.assertEqual(first_start(data, root=True), [])  # tweede start: zelfde sleutels, geen wijziging

    def test_gebruiker_568_als_benoemde_regel_is_toegestaan_ook_als_de_eigenaar_anders_is(self):
        entries = [ace(OWNER, FULL, special=True), ace(568, MODIFY)]
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(storage.acl_refusal(xdr(entries), os.stat(d)))
            # Alleen de gebruiker apps telt; leden van een groep 568 kunnen anderen zijn.
            self.assertIn("groep 568", storage.acl_refusal(xdr([*entries, ace(568, MODIFY, GROUP)]), os.stat(d)))


def main_als_root(data, **kwargs):
    system = SimpleNamespace(**{**vars(os), "geteuid": lambda: 0, "umask": lambda _mask: 0})
    return (
        patch.object(supervisor, "DATA", data),
        patch.object(supervisor, "os", system),
        patch.object(supervisor, "zigbee_groups", return_value=None),
        patch.object(supervisor.signal, "signal"),
        patch.object(supervisor.shutil, "which", return_value=None),
        *(patch.object(supervisor, name, **value) for name, value in kwargs.items()),
    )


class SupervisorTest(unittest.TestCase):
    def test_rootfase_herstelt_de_acl_na_de_eigendomsoverdracht_en_logt_dat(self):
        with tempfile.TemporaryDirectory() as d, NagebootsteZfs(restricted=False).actief() as zfs:
            data = Path(d)
            zfs.set(data, preset_apps())
            order = []
            with contextlib.ExitStack() as stack:
                for p in main_als_root(data, transfer_ownership={"side_effect": lambda _d: order.append("chown")},
                                       drop_privileges={"side_effect": lambda: order.append("drop")}):
                    stack.enter_context(p)
                log = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                self.assertEqual(supervisor.main(), 1)
            self.assertEqual(order, ["chown", "drop"])
            self.assertIn(f"NFSv4-ACL van {data} teruggebracht tot de Unix-modus", log.getvalue())
            self.assertIsNone(zfs.entries(str(data)))

    def test_restricted_wacht_op_rechtenherstel_en_gaat_zelf_door_na_strip_acl(self):
        with tempfile.TemporaryDirectory() as d, NagebootsteZfs(restricted=True).actief() as zfs:
            data = Path(d)
            zfs.set(data, preset_apps())
            pogingen = []

            def strip_acl_door_gebruiker(seconden):
                pogingen.append(seconden)
                zfs.set(data, None)  # de gebruiker kiest in TrueNAS Strip ACL
                return False

            with contextlib.ExitStack() as stack:
                for p in main_als_root(data, transfer_ownership={}, drop_privileges={},
                                       wacht={"side_effect": strip_acl_door_gebruiker}):
                    stack.enter_context(p)
                stack.enter_context(patch.object(supervisor, "_vorige_wachtmelding", None))
                log = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                # Tweede poging komt voorbij de rechten en stopt pas bij de (hier ontbrekende) pg_dump.
                self.assertEqual(supervisor.start(), 1)
            self.assertEqual(pogingen, [30])
            text = log.getvalue()
            self.assertIn(f"Wacht op rechtenherstel: De NFSv4-ACL van {data} kan niet worden aangescherpt", text)
            self.assertIn("errno EPERM", text)
            self.assertIn("controleert elke 30 seconden opnieuw", text)
            self.assertIn("pg_dump ontbreekt", text)
            self.assertNotIn("Opstarten mislukt", text)

    def test_wachten_eindigt_direct_bij_stop_en_herhaalt_de_melding_niet(self):
        with (
            patch.object(supervisor, "main", return_value=supervisor.WACHT) as main,
            patch.object(supervisor, "wacht", side_effect=[False, False, True]) as wacht,
            patch.object(supervisor.runtime.time, "sleep") as sleep,
        ):
            self.assertEqual(supervisor.start(), 0)
        self.assertEqual(main.call_count, 3)
        wacht.assert_called_with(30)
        sleep.assert_not_called()  # geen 60 s nawachten: dit is geen fout die stopt
        with patch.object(supervisor, "_vorige_wachtmelding", None), \
                contextlib.redirect_stderr(io.StringIO()) as log:
            for _ in range(3):
                supervisor.wachtmelding("Wacht op rechtenherstel: x.")
            supervisor.wachtmelding("Wacht op rechtenherstel: y.")
        self.assertEqual(log.getvalue().count("Wacht op rechtenherstel"), 2)

    def test_wacht_reageert_op_sigterm(self):
        handlers = {}
        with (
            patch.object(supervisor, "_stop", False),
            patch.object(supervisor.signal, "signal", side_effect=lambda sig, h: handlers.__setitem__(sig, h)),
            patch.object(supervisor.time, "sleep", side_effect=lambda _s: handlers[supervisor.signal.SIGTERM]()),
        ):
            self.assertTrue(supervisor.wacht(30))

    def test_stop_tijdens_main_beeindigt_ook_het_wachten(self):
        with patch.object(supervisor, "_stop", False), patch.object(supervisor.signal, "signal"), \
                patch.object(supervisor.time, "sleep") as sleep:
            supervisor.Supervisor({}).stop()  # handler van main(), vóór wacht() zijn eigen handler zet
            self.assertTrue(supervisor.wacht(30))
        sleep.assert_not_called()

    def test_andere_systeemfout_noemt_stap_pad_en_errno_en_wacht(self):
        error = OSError(errno.EROFS, "Read-only file system", "/appdata/postgres")
        with tempfile.TemporaryDirectory() as d, contextlib.ExitStack() as stack:
            for p in main_als_root(Path(d), transfer_ownership={}, drop_privileges={},
                                   prepare_secrets={"side_effect": error}):
                stack.enter_context(p)
            stack.enter_context(patch.object(supervisor.shutil, "which", return_value="pg_dump"))
            stack.enter_context(patch.object(supervisor, "_vorige_wachtmelding", None))
            log = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            self.assertEqual(supervisor.main(), supervisor.WACHT)
        text = log.getvalue()
        for part in ("stap 'mappen en sleutels voorbereiden'", "EROFS (Read-only file system) op /appdata/postgres",
                     "schrijfbaar", "elke 30 seconden"):
            self.assertIn(part, text)

    def test_eperm_buiten_de_acl_noemt_ook_strip_acl(self):
        error = PermissionError(errno.EPERM, "Operation not permitted", "/appdata/app")
        with tempfile.TemporaryDirectory() as d, contextlib.ExitStack() as stack:
            for p in main_als_root(Path(d), transfer_ownership={"side_effect": error}):
                stack.enter_context(p)
            stack.enter_context(patch.object(supervisor, "_vorige_wachtmelding", None))
            log = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            self.assertEqual(supervisor.main(), supervisor.WACHT)
        self.assertIn("stap 'eigenaar 568:568 zetten': EPERM", log.getvalue())
        self.assertIn("Strip ACL (recursief)", log.getvalue())

    def test_terugvalprogramma_wacht_niet(self):
        error = OSError(errno.EIO, "Input/output error", "/appdata")
        with tempfile.TemporaryDirectory() as d, contextlib.ExitStack() as stack:
            for p in main_als_root(Path(d), transfer_ownership={"side_effect": error},
                                   check_layout={"return_value": False}):
                stack.enter_context(p)
            log = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            self.assertEqual(supervisor.main(offline_fallback=True), 1)
        self.assertIn("EIO (Input/output error) op /appdata", log.getvalue())
        self.assertNotIn("controleert elke", log.getvalue())


class DatasetNaamTest(unittest.TestCase):
    def test_mountinfo(self):
        with tempfile.TemporaryDirectory() as d:
            info = Path(d) / "mountinfo"
            info.write_text("1 0 0:1 / / rw - overlay overlay rw\n"
                            "2 1 0:2 / /appdata rw,relatime - zfs tank/apps/smart\\040home rw,xattr,nfs4acl\n")
            self.assertEqual(storage.dataset_naam(info), "tank/apps/smart home")
            info.write_text("2 1 0:2 /sub /appdata rw - zfs tank/apps rw\n")
            self.assertEqual(storage.dataset_naam(info), "tank/apps (map /sub)")
            info.write_text("2 1 0:2 / /appdata rw - ext4 /dev/sda1 rw\n")
            self.assertEqual(storage.dataset_naam(info), "die aan /appdata is gekoppeld")
            self.assertEqual(storage.dataset_naam(Path(d) / "ontbreekt"), "die aan /appdata is gekoppeld")


if __name__ == "__main__":
    unittest.main()
