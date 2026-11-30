"""Ingebruikname van appdata met behoud van bestaande waarden."""

import base64
import errno
import fcntl
import hashlib
import os
import re
import secrets
import stat
import struct
import subprocess
import tempfile
from pathlib import Path

from .runtime import DATA, GID, UID

ASSETS = Path("/opt/shc")
ZIGBEE = Path("/dev/zigbee")
ADAPTERS = {"ember", "zstack", "deconz", "zigate", "zboss"}
PASSWORD = re.compile(r"[A-Za-z0-9_-]{32,128}")
FIRST_START = ".eerste-start"
CORE_DIRS = ("postgres", "app", "backups", "secrets", "mosquitto")
CORE_SECRETS = ("app-key", "mqtt-shc")
SNAPSHOT_HERSTEL = (
    "Zet de bijbehorende snapshot terug op aparte opslag. Bereid de offline kopie met de huidige "
    "shc-api prepare-connector-fallback voor. Tot exitcode 0 blijft de oude worker uit."
)
INCOMPLETE = f"De bestaande database is onvolledig. {SNAPSHOT_HERSTEL}"
PENDING_PREFIX = ".nieuw-"
# TrueNAS-ZFS (acltype NFSv4): vijf getallen per regel; een lege waarde schrijven is Strip ACL.
NFS4_ACL = "system.nfs4_acl_xdr"
ADMIN_GID = 544  # builtin_administrators
# READ_ATTRIBUTES, READ_NAMED_ATTRS, READ_ACL, SYNCHRONIZE: ZFS geeft dit group@ en everyone@ in elke triviale
# ACL (acl_trivial_access_masks), ook bij 0600. Het geeft geen toegang tot de inhoud.
METADATA = 0x120088
INHERIT_FLAGS = 0x0F  # FILE_, DIRECTORY_, NO_PROPAGATE_ en INHERIT_ONLY_ACE
ACE_FLAGS = INHERIT_FLAGS | 0x40 | 0x80  # plus IDENTIFIER_GROUP en INHERITED: NFS41_FLAGS in zpl_xattr.c
SPECIAL = {1: "owner@", 2: "group@", 3: "everyone@"}


class RechtenFout(ValueError):
    """De rechten van de opslag weigeren de start; de bewaker wacht op herstel en controleert opnieuw."""


def dataset_naam(mountinfo: Path = Path("/proc/self/mountinfo")) -> str:
    """De ZFS-dataset achter /appdata, zoals de kernel die in mountinfo noemt (veld na het streepje)."""
    try:
        for line in mountinfo.read_text().splitlines():
            fields = line.split()
            if len(fields) > 4 and fields[4] == str(DATA) and "-" in fields:
                dash = fields.index("-")
                if fields[dash + 1:dash + 2] == ["zfs"] and len(fields) > dash + 2:
                    name = fields[dash + 2].replace("\\040", " ")
                    return name if fields[3] == "/" else f"{name} (map {fields[3]})"
    except OSError:
        pass
    return f"die aan {DATA} is gekoppeld"


def rechten_herstel() -> str:
    return (
        f"Herstel: Strip ACL (recursief) op de dataset {dataset_naam()} in TrueNAS (Datasets → Edit Permissions), "
        "met eigenaar en groep apps (568:568). Start de app zonder Custom User: dan zet zij zelf modus 0600 op de "
        "sleutels (map secrets 0700). Ook toegestaan is een NFSv4-ACL waarin alleen owner@, apps (568), root en "
        "builtin_administrators (544) meer dan metadata krijgen."
    )


def weigering(wat: str, info: os.stat_result, reason: str, error: OSError | None = None) -> str:
    fout = f", errno {errno.errorcode.get(error.errno, error.errno)}: {error.strerror}" if error else ""
    return (f"{wat} (eigenaar {info.st_uid}:{info.st_gid}, modus {stat.S_IMODE(info.st_mode):04o}{fout}): "
            f"{reason}. {rechten_herstel()}")


def check_layout(data: Path) -> bool:
    """Herken lege of aantoonbaar nog niet gebruikte opslag vóór chown en initdb."""
    first, _ = _check_layout(data)
    return first


def _check_layout(data: Path) -> tuple[bool, Path | None]:
    if not stat.S_ISDIR(data.lstat().st_mode):
        raise ValueError("De opslag moet een gewone map zijn.")
    entries = {p.name for p in data.iterdir()}
    if not entries:
        return True, None
    allowed = {*CORE_DIRS, "zigbee2mqtt", FIRST_START}
    if entries - allowed or any(not stat.S_ISDIR((data / name).lstat().st_mode) for name in entries):
        raise ValueError("Onbekende opslag. Bewaar deze map en herstel een back-up op aparte opslag.")
    legacy = ("secrets/secret_key", "secrets/db_password", "secrets/mqtt_shc_password", "postgres/PG_VERSION")
    if any(os.path.lexists(data / name) for name in legacy):
        raise ValueError("Opslag van de vorige Compose-installatie. Herstel de back-up op aparte opslag.")
    cluster = data / "postgres/data"
    first = FIRST_START in entries
    leftover = None
    if first:
        # De bewaker maakt deze markering vóór de eerste bestanden en verwijdert
        # haar vóór de API, worker en optionele diensten toegang krijgen.
        for name in ("app", "backups", "mosquitto", "zigbee2mqtt"):
            if name in entries and any((data / name).iterdir()):
                raise ValueError(INCOMPLETE)
        leftover = first_start_leftover(data)
        if leftover is not None and not set(CORE_DIRS).issubset(entries):
            raise ValueError(INCOMPLETE)
        if "postgres" in entries:
            for path in (data / "postgres").iterdir():
                if leftover is not None:
                    raise ValueError(INCOMPLETE)
                if path == cluster:
                    continue
                if not (path.name.startswith(".init-") and not path.is_symlink()
                        and path.is_dir() and not any(path.iterdir())):
                    raise ValueError(INCOMPLETE)
    needs_cluster = not first or os.path.lexists(cluster)
    for name in CORE_SECRETS:
        path = data / "secrets" / name
        if not needs_cluster and not os.path.lexists(path):
            continue
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"Bestaande opslag mist {name}. Zet de oorspronkelijke geheimen uit de snapshot terug.")
    if not needs_cluster:
        return True, leftover
    version = cluster / "PG_VERSION"
    if cluster.is_symlink() or version.is_symlink() or not version.is_file():
        raise ValueError(INCOMPLETE)
    with version.open("rb") as source:
        if source.read(16).strip() != b"16":
            raise ValueError("De bestaande database vereist een andere PostgreSQL-versie. Bewaar de snapshot.")
    return first, None


def first_start_leftover(data: Path) -> Path | None:
    marker = data / FIRST_START
    secret_dir = data / "secrets"
    pending = list(marker.iterdir())
    if secret_dir.is_dir():
        pending.extend(p for p in secret_dir.iterdir() if p.name not in CORE_SECRETS)
    if not pending:
        return None
    if len(pending) != 1:
        raise ValueError(INCOMPLETE)
    path = pending[0]
    info = path.lstat()
    if (not path.name.startswith(PENDING_PREFIX) or not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != path.parent.stat().st_uid):
        raise ValueError(INCOMPLETE)

    named = tuple(name for name in CORE_SECRETS if path.name.startswith(f"{PENDING_PREFIX}{name}-"))
    # Oude versies lieten in secrets ook namen zonder sleutelnaam achter.
    # Daar is alleen een tweede naam voor een vastgelegde inode herkenbaar.
    candidates = CORE_SECRETS if not named and path.parent == secret_dir else named
    for name in candidates:
        key = secret_dir / name
        if path.name == f"{PENDING_PREFIX}{name}-":
            continue
        if os.path.lexists(key):
            if info.st_nlink == 2 and os.path.samestat(info, key.lstat()):
                return path
        elif named and info.st_nlink == 1:
            # Een afgebroken schrijfbestand kan ook leeg of onvolledig zijn.
            return path
    raise ValueError(INCOMPLETE)


def transfer_ownership(data: Path) -> None:
    # Doorloop uitsluitend deze opslag, zonder symlinks of harde links over te nemen.
    if not stat.S_ISDIR(data.lstat().st_mode):
        raise ValueError("De opslag moet een map zijn.")
    device = data.stat().st_dev
    for _, dirs, files, fd in os.fwalk(data, onerror=_raise):
        info = os.fstat(fd)
        if (info.st_uid, info.st_gid) != (UID, GID):
            os.fchown(fd, UID, GID)
        for name in dirs[:]:
            entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISDIR(entry.st_mode) or entry.st_dev != device:
                dirs.remove(name)
        for name in files:
            entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1:
                if (entry.st_uid, entry.st_gid) != (UID, GID):
                    os.chown(name, UID, GID, dir_fd=fd, follow_symlinks=False)


def _raise(error: OSError) -> None:
    raise error


def directory(path: Path) -> None:
    path.mkdir(mode=0o700, exist_ok=True)
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise ValueError(f"De opslagmap {path.name} is geen gewone map.")
    try:
        path.chmod(0o700)
    except PermissionError as error:
        # ZFS met aclmode restricted weigert chmod bij een uitgebreide NFSv4-ACL; die volstaat als ze privé is.
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            acl = nfs4_acl(fd)
            reason = acl_refusal(acl, info) if acl is not None else "chmod is geweigerd"
        finally:
            os.close(fd)
        if reason:
            raise RechtenFout(weigering(f"De map {path} kan niet op modus 0700 worden gezet", info, reason,
                                        error)) from None


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def create_once(path: Path, content: bytes) -> None:
    if os.path.lexists(path):
        return
    # De uiteindelijke naam wordt pas zichtbaar als de inhoud is weggeschreven.
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f"{PENDING_PREFIX}{path.name}-") as out:
        out.write(content)
        out.flush()
        os.fsync(out.fileno())
        try:
            os.link(out.name, path)
        except FileExistsError:
            return
        sync_directory(path.parent)
    sync_directory(path.parent)


def read_private(path: Path, limit: int = 4096) -> str:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as source:
        reason = private_refusal(source.fileno())
        if reason:
            raise RechtenFout(weigering(f"De bestandsrechten van {path} zijn ongeldig", os.fstat(source.fileno()),
                                        reason))
        try:
            raw = source.read(limit + 1)
        except UnicodeError:
            raw = ""
    value = raw.strip()
    if not value or len(raw) > limit:
        raise ValueError(f"De inhoud van {path.name} is ongeldig.")
    return value


def nfs4_acl(fd: int) -> bytes | None:
    try:
        return os.getxattr(fd, NFS4_ACL)
    except OSError as error:
        if error.errno in (errno.ENODATA, errno.EOPNOTSUPP):
            return None  # Geen NFSv4-dataset: alleen de Unix-modus telt (een POSIX-ACL valt onder de groepsbits).
        raise


def acl_entries(data: bytes) -> list[tuple[int, int, int, int, int]]:
    if len(data) < 8 or len(data) != 8 + 20 * struct.unpack_from(">II", data)[1]:
        raise ValueError("onbekende ACL-lengte")
    return list(struct.iter_unpack(">5I", data[8:]))


def acl_refusal(data: bytes, info: os.stat_result) -> str | None:
    """Toegestaan: meer dan metadata alleen voor de app-gebruiker (eigenaar), root en builtin_administrators.
    Zoals zfs_zaccess_aces_check: elk type behalve DENY geeft toegang (ook AUDIT en ALARM) en INHERIT_ONLY
    geldt alleen bij een map niet voor het object zelf. Een onbekend type of onbekende vlag wordt geweigerd."""
    try:
        entries = acl_entries(data)
    except ValueError:
        return "de NFSv4-ACL is onleesbaar"
    weg = []
    for kind, flags, special, mask, who in entries:
        if kind > 3 or flags & ~ACE_FLAGS or special & ~1:
            return f"de NFSv4-ACL bevat een onbekend regeltype of onbekende vlag (type {kind}, vlaggen {flags:#x})"
        if kind == 1 or (flags & 0x08 and stat.S_ISDIR(info.st_mode)) or not mask & ~METADATA:
            continue
        if special:
            name = SPECIAL.get(who, "een onbekende speciale partij")
            party = {1: ("gebruiker", info.st_uid), 2: ("groep", info.st_gid)}.get(who)
        else:
            party = ("groep" if flags & 0x40 else "gebruiker", who)
            name = f"{party[0]} {who}"
        # De aanroeper bewijst dat de eigenaar de app-gebruiker 568 is.
        if party not in {("gebruiker", info.st_uid), ("gebruiker", UID), ("gebruiker", 0), ("groep", ADMIN_GID)}:
            weg.append(f"{name} (masker {mask:#x})")
    return f"de NFSv4-ACL geeft {', '.join(weg)} toegang; deze regels moeten weg" if weg else None


def private_refusal(fd: int) -> str | None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        return "het is geen gewoon bestand"
    if info.st_uid != os.geteuid():
        return f"eigenaar is {info.st_uid} in plaats van {os.geteuid()}"
    try:
        acl = nfs4_acl(fd)
    except OSError:
        return "de NFSv4-ACL is niet leesbaar"
    if acl is not None:
        return acl_refusal(acl, info)
    mode = stat.S_IMODE(info.st_mode)
    return f"modus {mode:04o} geeft groep of anderen toegang" if mode & 0o077 else None


def strip_acls(data: Path) -> list[str]:
    """Rootfase: breng een te ruime NFSv4-ACL (zoals die van de datasetpreset Apps) terug tot de Unix-modus,
    voor /appdata, de kernmappen en de bestanden in secrets. Nieuwe bestanden erven dan niets meer."""
    changed = []
    device = data.stat().st_dev
    secret_dir = data / "secrets"
    paths = [data, *(data / name for name in (*CORE_DIRS, FIRST_START))]
    if secret_dir.is_dir() and not secret_dir.is_symlink():
        paths += sorted(secret_dir.iterdir())
    for path in paths:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        except OSError as error:
            if error.errno == errno.ELOOP:
                continue  # Symlinks volgt de app niet; de controles hierna weigeren ze.
            raise
        try:
            info = os.fstat(fd)
            if info.st_dev != device:
                continue  # Een geneste mount (andere dataset) laat de app staan, net als transfer_ownership.
            secret = path.parent == secret_dir and stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            acl = nfs4_acl(fd) if secret or stat.S_ISDIR(info.st_mode) else None
            reason = acl_refusal(acl, info) if acl is not None else None
            if not reason:
                continue
            try:
                trivial = all(kind in (0, 1) and special and not flags & INHERIT_FLAGS
                              for kind, flags, special, _, _ in acl_entries(acl))
            except ValueError:
                trivial = False
            try:
                if not trivial:
                    os.setxattr(fd, NFS4_ACL, b"")  # Als root met CAP_FOWNER; houdt de huidige modus aan.
                    changed.append(f"NFSv4-ACL van {path} teruggebracht tot de Unix-modus ({reason}).")
                if secret:
                    os.fchmod(fd, 0o600)  # Na Strip ACL is de ACL triviaal, dus ook aclmode restricted staat dit toe.
            except PermissionError as error:
                # ZFS met aclmode restricted weigert setacl en chmod (EPERM); niet omzeilen, wel precies melden.
                raise RechtenFout(weigering(f"De NFSv4-ACL van {path} kan niet worden aangescherpt", info, reason,
                                            error)) from None
        finally:
            os.close(fd)
    return changed


def password(path: Path) -> str:
    value = read_private(path)
    if not PASSWORD.fullmatch(value):
        raise ValueError(f"De inhoud van {path.name} is ongeldig.")
    return value


def prepare_secrets(data: Path) -> str:
    first, leftover = _check_layout(data)
    secret_dir = data / "secrets"
    values = {name: password(secret_dir / name) for name in CORE_SECRETS if os.path.lexists(secret_dir / name)}
    if first:
        (data / FIRST_START).mkdir(mode=0o700, exist_ok=True)
        sync_directory(data)
    for part in CORE_DIRS:
        directory(data / part)
    if first:
        sync_directory(data)
    if leftover is not None:
        sync_directory(secret_dir)
        leftover.unlink()
        sync_directory(leftover.parent)
    for name in CORE_SECRETS:
        if name not in values:
            path = secret_dir / name
            if first:
                create_once(path, (secrets.token_urlsafe(48) + "\n").encode())
            values[name] = password(path)
    return values["mqtt-shc"]


def finish_first_start(data: Path) -> None:
    (data / FIRST_START).rmdir()
    sync_directory(data)


def prepare_zigbee(path: Path) -> str:
    adapter = os.environ.get("SHC_ZIGBEE_ADAPTER", "ember")
    if adapter not in ADAPTERS:
        raise ValueError("SHC_ZIGBEE_ADAPTER is ongeldig. Kies ember, zstack, deconz, zigate of zboss.")
    # Een bronexport zet de lege map tot hervatten alleen-lezen, ook na procesherstart.
    path.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if not os.fstat(fd).st_mode & 0o200:
            raise ValueError("De Zigbee-opslag is gepauzeerd.")
        os.fchmod(fd, 0o700)
        return _configure_zigbee(path, adapter)
    finally:
        os.close(fd)


def _configure_zigbee(path: Path, adapter: str) -> str:
    config = path / "configuration.yaml"
    secret = path / "secret.yaml"
    first = not any(path.iterdir())
    if not first and not (config.is_file() and secret.is_file()):
        raise ValueError("De Zigbee-opslag is onvolledig. Zet de oorspronkelijke Zigbee-bestanden terug.")
    if first:
        template = (ASSETS / "zigbee2mqtt.yaml.template").read_text()
        initial = template.replace("mqtt://mosquitto:1883", "mqtt://127.0.0.1:1883").replace("__ADAPTER__", adapter)
        create_once(config, initial.encode())
        create_once(secret, f"mqtt_password: '{secrets.token_urlsafe(48)}'\n".encode())
    if not isinstance(read_yaml(config, 1024 * 1024), dict):
        raise ValueError("De inhoud van configuration.yaml is ongeldig.")
    values = read_yaml(secret, 4096)
    password = values.get("mqtt_password") if isinstance(values, dict) else None
    if not isinstance(password, str) or not PASSWORD.fullmatch(password):
        raise ValueError("De inhoud van secret.yaml is ongeldig.")
    return password


def read_yaml(path: Path, limit: int):
    import yaml

    try:
        return yaml.safe_load(read_private(path, limit))
    except yaml.YAMLError:
        raise ValueError(f"De inhoud van {path.name} is ongeldig.") from None


def prepare_broker(run_dir: Path, mqtt_dir: Path, app_password: str, zigbee_password: str | None) -> Path:
    config = run_dir / "mosquitto.conf"
    passwords = run_dir / "mqtt-users"
    acl = run_dir / "mqtt-acl"
    create_once(acl, (ASSETS / "acl").read_bytes())
    # Mosquitto-formaat $7$ (PBKDF2-SHA512). Ook een afgebroken start laat uitsluitend hashes achter.
    users = {"shc": app_password}
    if zigbee_password is not None:
        users["zigbee2mqtt"] = zigbee_password
    lines = []
    for user, value in users.items():
        salt = secrets.token_bytes(12)
        rounds = 100_000
        digest = hashlib.pbkdf2_hmac("sha512", value.encode(), salt, rounds)
        lines.append(f"{user}:$7${rounds}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}\n")
    create_once(passwords, "".join(lines).encode())
    config.write_text(
        "listener 1883 127.0.0.1\nallow_anonymous false\n"
        f"password_file {passwords}\nacl_file {acl}\n"
        f"persistence true\npersistence_location {mqtt_dir}/\nlog_dest stderr\n"
    )
    return config


def prepare_web(run_dir: Path, env: dict[str, str]) -> None:
    (run_dir / "shc-config").mkdir()
    subprocess.run(  # noqa: S603 - bestaand vast configscript
        ["/bin/sh", str(ASSETS / "15-shc-config.sh")],
        env={**env, "SHC_CONFIG_DIR": str(run_dir / "shc-config")},
        check=True,
    )
    # Gebruik de bestaande proxy-, cache- en veiligheidsregels, met een vaste upstream
    # en zonder vertrouwen in Cloudflare of in doorgestuurde headers van de cliënt.
    template = (ASSETS / "nginx.conf.template").read_text()
    excluded = (
        '"${TUNNEL_IP}:https"', "set_real_ip_from ", "real_ip_header ",
        "resolver ", "resolver_timeout ", "access_log /var/log/nginx/access.log ",
    )
    web = "\n".join(line for line in template.splitlines() if not line.lstrip().startswith(excluded))
    web = web.replace("${API_UPSTREAM}", "127.0.0.1:8000")
    web = web.replace(
        'proxy_set_header Forwarded "";',
        'proxy_set_header Forwarded "";\n        proxy_set_header X-Forwarded-Host "";',
    )
    web = web.replace("/tmp/shc-config/config.json", str(run_dir / "shc-config/config.json"))  # noqa: S108 - sjabloon
    web = web.replace(
        "    location = /healthz {",
        "    location = /readyz { proxy_pass $api_upstream; }\n\n    location = /healthz {",
    )
    (run_dir / "web.conf").write_text(web)
    (run_dir / "nginx.conf").write_bytes((ASSETS / "nginx.conf").read_bytes())
