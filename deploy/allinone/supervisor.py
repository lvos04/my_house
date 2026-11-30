"""PID 1, opslag, startvolgorde en herstart van de Custom App."""

import contextlib
import errno
import fcntl
import os
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import runtime
from .runtime import ALIVE, API_READY, DATA, GID, PG_SOCKET, RECOVERY, UID, drop_privileges, http_status
from .storage import (
    ASSETS,
    SNAPSHOT_HERSTEL,
    ZIGBEE,
    RechtenFout,
    check_layout,
    finish_first_start,
    prepare_broker,
    prepare_secrets,
    prepare_web,
    prepare_zigbee,
    rechten_herstel,
    strip_acls,
    sync_directory,
    transfer_ownership,
)
from .zigbee_sandbox import restrict_files

SCHEMA_NIEUWER = 3
WACHT = 75  # EX_TEMPFAIL: de bewaker wacht en controleert opnieuw, de container stopt niet
HERCONTROLE = 30
# Bij de build vastgelegd: VERSION en de workerhash uit shc_allinone.startpad.
SOFTWARE = ASSETS / "software"
ZIGBEE_JS = Path("/opt/zigbee2mqtt")
ZIGBEE_RUNTIME = Path("/opt/zigbee-runtime")


class StartFout(Exception):
    pass


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def zigbee_bounding_set_empty() -> bool:
    try:
        return int(runtime.identity()["CapBnd"], 16) == 0
    except (OSError, KeyError, ValueError):
        return False


def zigbee_groups(path: Path, *, root: bool) -> tuple[int, ...] | None:
    try:
        device = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISCHR(device.st_mode):
        return None
    if not root:
        if not zigbee_bounding_set_empty():
            log("Zigbee2MQTT blijft uit: een lege bounding set voor gebruiker 568 is vereist.")
            return None
        if os.access(path, os.R_OK | os.W_OK):
            return ()
    else:
        mode = device.st_mode
        if device.st_uid == UID:
            if mode & 0o600 == 0o600:
                return ()
        elif device.st_gid == GID:
            if mode & 0o060 == 0o060:
                return ()
        elif mode & 0o006 == 0o006:
            return ()
        elif device.st_gid != 0 and mode & 0o060 == 0o060:
            return (device.st_gid,)
    log("Zigbee2MQTT blijft uit: gebruiker 568 kan het apparaat niet lezen en schrijven.")
    return None


def broker_accepts(password: str, username: str = "shc") -> bool:
    from paho.mqtt.client import CallbackAPIVersion, Client

    accepted = None

    def connected(_client, _userdata, _flags, reason, _properties):
        nonlocal accepted
        accepted = not reason.is_failure

    client = Client(CallbackAPIVersion.VERSION2)
    client.on_connect = connected
    client.username_pw_set(username, password)
    try:
        client.connect("127.0.0.1", 1883, keepalive=10)
        deadline = time.monotonic() + 1
        while accepted is None and time.monotonic() < deadline and client.loop(timeout=0.2) == 0:
            pass
        return accepted is True
    except OSError:
        return False
    finally:
        client.disconnect()


def signal_group(pid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pid, sig)


def stop_child(process: subprocess.Popen, *, postgres: bool = False) -> None:
    if postgres:
        process.send_signal(signal.SIGINT)  # PostgreSQL: stop verbindingen en maak een checkpoint.
    else:
        signal_group(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        signal_group(process.pid, signal.SIGKILL)
        process.wait()
    if not postgres:
        signal_group(process.pid, signal.SIGKILL)  # Ruim eventueel achtergebleven nakomelingen op.


class Zigbee:
    """Eén bewaker erft uitsluitend de eventueel benodigde apparaatgroep."""

    def __init__(self, groups: tuple[int, ...], storage_fd: int | None = None):
        read_fd, self.write_fd = os.pipe()
        self.pid = os.fork()
        if self.pid:
            os.close(read_fd)
            return
        os.close(self.write_fd)
        try:
            if storage_fd is not None:
                os.close(storage_fd)
            os.setsid()
            drop_privileges(groups)
            os.environ.clear()
            if not zigbee_bounding_set_empty():
                log("Zigbee2MQTT blijft uit: een lege bounding set voor gebruiker 568 is vereist.")
                return
            if not os.access(ZIGBEE, os.R_OK | os.W_OK):
                log("Zigbee2MQTT blijft uit: gebruiker 568 heeft geen toegang tot het apparaat.")
                return
            # De ouder maakt de Zigbee-map als 568. Het eerste plusteken volgt na de brokeraanmelding.
            while command := os.read(read_fd, 1):
                if command == b"+":
                    try:
                        restrict_files(ZIGBEE_JS, ZIGBEE_RUNTIME, DATA / "zigbee2mqtt", ZIGBEE)
                    except OSError:
                        log("Zigbee2MQTT blijft uit: de kernel kan de bestandstoegang niet veilig begrenzen.")
                        return
                    self.watch(read_fd, enabled=True)
                    break
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            log("Zigbee2MQTT blijft uit: de veilige start is mislukt.")
        finally:
            os._exit(0)

    def enable(self, enabled: bool) -> None:
        with contextlib.suppress(BrokenPipeError):
            os.write(self.write_fd, b"+" if enabled else b"-")

    def close(self) -> None:
        os.close(self.write_fd)
        with contextlib.suppress(ChildProcessError):
            os.waitpid(self.pid, 0)

    @staticmethod
    def watch(read_fd: int, *, enabled: bool = False) -> None:
        # Geen geheim in argumenten: de broker leest een hashbestand, Node leest secret.yaml.
        env = dict(
            LD_LIBRARY_PATH=f"{ZIGBEE_RUNTIME}/lib:{ZIGBEE_RUNTIME}/usr/lib",
            ZIGBEE2MQTT_DATA=str(DATA / "zigbee2mqtt"),
            ZIGBEE2MQTT_CONFIG_FRONTEND_ENABLED="false",
            ZIGBEE2MQTT_CONFIG_MQTT_SERVER="mqtt://127.0.0.1:1883",
            ZIGBEE2MQTT_CONFIG_SERIAL_PORT=str(ZIGBEE),
            Z2M_ONBOARD_NO_SERVER="1",
            NODE_ENV="production",
        )
        process = None
        start_at, delay = 0.0, 2
        try:
            while True:
                if select.select([read_fd], [], [], 0.25)[0]:
                    commands = os.read(read_fd, 64)
                    if not commands:
                        return
                    if b"-" in commands and process is not None:
                        stop_child(process)
                        process = None
                    enabled = commands[-1:] == b"+"
                now = time.monotonic()
                if process is not None and process.poll() is not None:
                    stop_child(process)
                    process = None
                    if now - start_at >= 60:
                        delay = 2
                    log(f"Zigbee2MQTT is gestopt. Nieuwe poging over {delay} seconden.")
                    start_at = now + delay
                    delay = min(delay * 2, 60)
                if enabled and process is None and now >= start_at:
                    process = subprocess.Popen(  # noqa: S603 - vaste Node-runtime en toepassing
                        [str(ZIGBEE_RUNTIME / "usr/bin/node"), "index.js"],
                        cwd=ZIGBEE_JS, env=env, start_new_session=True,
                    )
                    log(f"Zigbee2MQTT gestart als gebruiker {os.geteuid()}.")
                    start_at = now
        finally:
            if process is not None:
                stop_child(process)


def psql_answer(env: dict, query: str, database: str) -> bytes | None:
    """Antwoord van de ingebouwde PostgreSQL; None bij fout of time-out (onder belasting kan psql traag zijn)."""
    try:
        test = subprocess.run(  # noqa: S603 - vaste socket en queries
            ["psql", "-XAtq", "-d", database, "-c", query],  # noqa: S607 - ingebouwde PostgreSQL-client
            env=env, check=False, timeout=15,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return None
    return test.stdout.strip() if test.returncode == 0 else None


class Supervisor:
    def __init__(self, env: dict[str, str], *, fallback_output=None):
        self.env = env
        self.children: dict[str, subprocess.Popen] = {}
        self.stopping = False
        self.new_storage = False
        self.fallback_output = fallback_output

    def stop(self, *_args) -> None:
        self.stopping = True
        stop_ontvangen()

    def reap_adopted(self) -> None:
        # PID 1 kan verweesde nakomelingen erven. Bewaakte kinderen houdt Popen zelf bij.
        tracked = {process.pid for process in self.children.values()}
        path = Path(f"/proc/self/task/{os.getpid()}/children")
        for child in map(int, path.read_text().split()):
            if child not in tracked:
                with contextlib.suppress(ChildProcessError):
                    os.waitpid(child, os.WNOHANG)

    def wait(self, probe, label: str, timeout: float = 45) -> None:
        deadline = time.monotonic() + timeout
        while not self.stopping and not self.failed_child():
            if probe():
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(0.25)
        raise StartFout(f"{label} is niet beschikbaar.")

    def start(self, name: str, cmd: list[str]) -> subprocess.Popen:
        output = self.fallback_output if name == "terugval" else None
        process = subprocess.Popen(cmd, env=self.env, stdout=output, start_new_session=True)  # noqa: S603 - vaste dienst
        self.children[name] = process
        return process

    def run(self, name: str, cmd: list[str]) -> int:
        process = self.start(name, cmd)
        while not self.stopping and process.poll() is None:
            time.sleep(0.1)
        if self.stopping:
            raise StartFout("Stop ontvangen tijdens het opstarten.")
        del self.children[name]
        return process.returncode

    def database(self) -> None:
        pgdata = DATA / "postgres" / "data"
        if not pgdata.exists():
            if not self.new_storage:
                raise StartFout(f"De bestaande database ontbreekt. {SNAPSHOT_HERSTEL}")
            with tempfile.TemporaryDirectory(dir=pgdata.parent, prefix=".init-") as temp:
                staging = Path(temp) / "data"
                command = ["initdb", "-D", str(staging), "-U", "apps", "--auth-local=peer", "--auth-host=reject",
                           "--encoding=UTF8", "--locale=C.UTF-8"]
                if self.run("initialisatie", command):
                    raise StartFout("De database kon niet worden geïnitialiseerd.")
                staging.rename(pgdata)
                sync_directory(pgdata.parent)
        self.start("postgres", ["postgres", "-D", str(pgdata), "-c", "listen_addresses=",
                               "-c", f"unix_socket_directories={PG_SOCKET}", "-c", "unix_socket_permissions=0700"])
        def database_answer(query: str, database: str = "postgres") -> bytes | None:
            return psql_answer(self.env, query, database)
        self.wait(lambda: database_answer("SELECT 1") == b"1", "PostgreSQL")
        if not self.new_storage:
            found = database_answer("SELECT 1 FROM pg_database WHERE datname = 'shc'")
            if found != b"1":
                raise StartFout(f"De bestaande applicatiedatabase ontbreekt of is onleesbaar. {SNAPSHOT_HERSTEL}")
            return
        databases = database_answer(
            "SELECT datname FROM pg_database WHERE NOT datistemplate AND datname <> 'postgres'",
        )
        # PostgreSQL 16 reserveert OID's onder 16384 voor systeemobjecten uit initdb.
        empty = ("SELECT NOT EXISTS (SELECT 1 FROM pg_class WHERE oid >= 16384) "
                 "AND NOT EXISTS (SELECT 1 FROM pg_namespace WHERE oid >= 16384)")
        if (databases not in (b"", b"shc") or database_answer(empty) != b"t"
                or (databases == b"shc" and database_answer(empty, "shc") != b"t")):
            raise StartFout("De eerste database-initialisatie kan niet veilig doorgaan. Controleer de snapshot.")
        if databases == b"":
            if self.run("databaseaanmaak", ["createdb", "shc"]):
                raise StartFout("De applicatiedatabase kon niet worden geopend of aangemaakt.")
        finish_first_start(DATA)
        self.new_storage = False

    def prepare_fallback(self) -> None:
        if self.run("terugval", ["shc-api", "prepare-connector-fallback"]):
            raise StartFout("De connectorwachtrij van de terugvalkopie kon niet worden afgesloten.")

    def start_services(self, directory: Path, config: Path, password: str, zigbee: Zigbee | None) -> None:
        ALIVE.unlink(missing_ok=True)
        if "postgres" not in self.children:
            self.database()
        code = self.run("migratie", ["shc-api", "migrate"])
        if code not in (0, SCHEMA_NIEUWER):
            raise StartFout("Database-update geweigerd. De app start zonder geslaagde migratie niet.")
        self.start("api", ["shc-api", "serve", "--host", "127.0.0.1", "--port", "8000"])
        if code == SCHEMA_NIEUWER:
            self.wait(lambda: http_status(RECOVERY) == 200, "Herstelinformatie")
        else:
            self.wait(lambda: http_status(API_READY) == 200, "API")
            self.start("worker", ["shc-api", "worker"])
        self.start(
            "nginx", ["nginx", "-p", str(directory) + "/", "-c", str(directory / "nginx.conf"), "-g", "daemon off;"],
        )
        if code == 0:
            self.start("mosquitto", ["mosquitto", "-c", str(config)])
            self.wait(lambda: broker_accepts(password), "MQTT-broker")
            if zigbee:
                zigbee.enable(True)

    def failed_child(self) -> str | None:
        return next((name for name, proc in self.children.items() if proc.poll() is not None), None)

    def shutdown(self) -> None:
        for name, proc in reversed(self.children.items()):
            stop_child(proc, postgres=name == "postgres")
        self.children.clear()

    def watch(self, run_dir: Path, config: Path, password: str, zigbee: Zigbee | None) -> None:
        while not self.stopping:
            try:
                self.start_services(run_dir, config, password, zigbee)
                while not self.stopping:
                    failed = self.failed_child()
                    if failed:
                        log(f"{failed} is gestopt. De bewaker start de kerndiensten opnieuw.")
                        break
                    self.reap_adopted()
                    time.sleep(0.25)
            finally:
                if zigbee:
                    zigbee.enable(False)
                self.shutdown()
            if not self.stopping:
                time.sleep(2)


def eigen_software() -> str | None:
    try:
        return SOFTWARE.read_text().strip() or None
    except FileNotFoundError:
        return None


def versie(software: str) -> tuple[int, ...] | None:
    found = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z.+_-]*)? [0-9a-f]{64}", software)
    return tuple(map(int, found.groups())) if found else None


def bewaak_versie(path: Path, eigen: str | None) -> None:
    """Vast startpad: weiger een oudere of andere build van dezelfde versie op opslag die al met nieuwere
    software draaide. Dit vervangt de binding die de workerhash in de modulenaam gaf (CUSTOM_APP.md)."""
    if eigen is None:
        raise StartFout("De image mist zijn softwareversie. Gebruik de vaste image uit de release.")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return  # Lege opslag of opslag van 0.3.2 of ouder: die software is ouder dan deze bewaking.
    with os.fdopen(fd, "rb") as source:
        vorige = source.read(256).decode(errors="replace").strip() if stat.S_ISREG(os.fstat(fd).st_mode) else ""
    if vorige == eigen:
        return
    oud, nieuw = versie(vorige), versie(eigen)
    if oud is not None and nieuw is not None and oud < nieuw:
        return
    raise StartFout(
        f"Deze opslag draaide al met software {vorige.split(' ')[0] or '(onleesbaar)'}; deze image is "
        f"{eigen.split(' ')[0]} met een andere worker. Een oudere of andere build start hier niet. Zet de Tag terug "
        "op de versie die hier het laatst draaide, of volg voor terugdraaien de offline terugvalprocedure "
        "(CUSTOM_APP.md, Updaten en terugdraaien)."
    )


def leg_software_vast(path: Path, eigen: str | None) -> None:
    if eigen is None:
        return
    with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=".softwareversie-", delete=False) as out:
        try:
            out.write(eigen + "\n")
            out.flush()
            os.fsync(out.fileno())
            os.replace(out.name, path)
        except OSError:
            os.unlink(out.name)
            raise
    sync_directory(path.parent)


def oorzaak(error: OSError) -> str:
    """Pad, errno en melding van een systeemfout; geen inhoud van bestanden of omgeving."""
    naam = errno.errorcode.get(error.errno, error.errno) if error.errno is not None else type(error).__name__
    paden = " → ".join(str(p) for p in (error.filename, error.filename2) if p is not None)
    return f"{naam} ({error.strerror or type(error).__name__}){f' op {paden}' if paden else ''}"


def service_env() -> dict[str, str]:
    # Een formulier- of Docker-variabele kan de socket of proxygrens niet omzetten.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PG")
           and k.upper() not in {"SHC_DATABASE_PASSWORD_FILE", "SHC_SECRET_KEY"}}
    env.update(
        HOME=str(DATA),
        PGHOST=str(PG_SOCKET),
        PGUSER="apps",
        SHC_DATABASE_URL=f"postgresql+asyncpg://apps@/shc?host={PG_SOCKET}",
        SHC_DATA_DIR=str(DATA / "app"),
        SHC_BACKUP_DIR=str(DATA / "backups"),
        SHC_ZIGBEE2MQTT_DIR=str(DATA / "zigbee2mqtt"),
        SHC_SECRET_KEY_FILE=str(DATA / "secrets" / "app-key"),
        SHC_WORKER_ALIVE_FILE=str(ALIVE),
        SHC_FORWARDED_ALLOW_IPS="127.0.0.1",
        SHC_MQTT_HOST="127.0.0.1",
        SHC_MQTT_COMPOSE_ALIAS="true",
        SHC_MQTT_PORT="1883",
        SHC_MQTT_USERNAME="shc",
        SHC_MQTT_PASSWORD_FILE=str(DATA / "secrets" / "mqtt-shc"),
    )
    return env


def main(*, offline_fallback: bool = False, fallback_output=None, versiebewaking: bool = False) -> int:
    os.umask(0o077)
    root = os.geteuid() == 0
    zigbee = None
    storage_fd = None
    stap = "opslag openen"
    software = DATA / "app" / "softwareversie"
    supervisor = Supervisor(service_env(), fallback_output=fallback_output)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, supervisor.stop)
    try:
        storage_fd = os.open(DATA, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(storage_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StartFout("Deze opslag is in gebruik door een andere app-instantie.") from None
        stap = "indeling controleren"
        supervisor.new_storage = check_layout(DATA)
        if offline_fallback and supervisor.new_storage:
            raise StartFout("De voorbereiding vereist een kopie van een bestaande installatie.")
        if versiebewaking:
            bewaak_versie(software, eigen_software())
        if root:
            stap = "eigenaar 568:568 zetten"
            transfer_ownership(DATA)
            stap = "ACL terugbrengen tot de Unix-modus"
            for message in strip_acls(DATA):
                log(message)
        stap = "rechtenwissel naar 568"
        if offline_fallback:
            drop_privileges()
            supervisor.database()
            supervisor.prepare_fallback()
            return 0
        groups = zigbee_groups(ZIGBEE, root=root)
        if groups is not None:
            zigbee = Zigbee(groups, storage_fd)
        drop_privileges()
        if not shutil.which("pg_dump"):
            raise StartFout("pg_dump ontbreekt. De database wordt niet gewijzigd.")
        stap = "mappen en sleutels voorbereiden"
        password = prepare_secrets(DATA)
        if supervisor.new_storage:
            stap = "database initialiseren"
            supervisor.database()
        stap = "softwareversie vastleggen"
        leg_software_vast(software, eigen_software())
        zigbee_password = None
        if zigbee:
            try:
                zigbee_password = prepare_zigbee(DATA / "zigbee2mqtt")
            except ValueError as error:
                log(f"Zigbee2MQTT blijft uit: {error}")
            except OSError:
                log("Zigbee2MQTT blijft uit: controleer de Zigbee-opslag en de bestandsrechten.")
            if zigbee_password is None:
                zigbee.close()
                zigbee = None
        stap = "web en broker voorbereiden"
        with tempfile.TemporaryDirectory(dir=DATA / "app", prefix=".run-") as run:
            run_dir = Path(run)
            prepare_web(run_dir, supervisor.env)
            config = prepare_broker(run_dir, DATA / "mosquitto", password, zigbee_password)
            stap = "diensten"
            supervisor.watch(run_dir, config, password, zigbee)
        return 0
    except StartFout as error:
        if not supervisor.stopping:
            log(f"Opstarten geweigerd: {error}")
        return 0 if supervisor.stopping and not offline_fallback else 1
    except RechtenFout as error:
        if supervisor.stopping:
            return 0
        return wachtmelding(f"Wacht op rechtenherstel: {error}", eenmalig=offline_fallback)
    except OSError as error:
        if supervisor.stopping:
            return 0
        hint = rechten_herstel() if error.errno in (errno.EPERM, errno.EACCES) else ""
        return wachtmelding(f"Opstarten mislukt bij stap '{stap}': {oorzaak(error)}. Controleer of /appdata "
                            f"schrijfbaar is voor gebruiker 568 en de rechtenwissel lukt. {hint}".rstrip(),
                            eenmalig=offline_fallback)
    except (KeyError, ValueError, subprocess.SubprocessError) as error:
        if isinstance(error, ValueError):
            log(f"Opstarten geweigerd: {error}")
        else:
            log(f"Opstarten mislukt bij stap '{stap}' ({type(error).__name__}).")
        return 1
    finally:
        if zigbee:
            zigbee.close()
        supervisor.shutdown()
        if storage_fd is not None:
            os.close(storage_fd)


_vorige_wachtmelding = None


def wachtmelding(message: str, *, eenmalig: bool = False) -> int:
    """Elke 30 s een nieuwe poging: herhaal alleen een gewijzigde melding in het log. Het eenmalige
    terugvalprogramma wacht niet; dat meldt de oorzaak en stopt met code 1."""
    global _vorige_wachtmelding
    if eenmalig:
        log(message)
        return 1
    if message != _vorige_wachtmelding:
        log(f"{message} De app controleert elke {HERCONTROLE} seconden opnieuw en gaat zelf door zodra het klopt; "
            "tot dan is de healthcheck unhealthy.")
    _vorige_wachtmelding = message
    return WACHT


_stop = False


def stop_ontvangen(*_args) -> None:
    # Ook een stop die binnenkomt tussen het einde van main() en het wachten telt.
    global _stop
    _stop = True


def wacht(seconden: float) -> bool:
    """Wacht tussen twee pogingen; True als een stop binnenkwam."""
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop_ontvangen)
    einde = time.monotonic() + seconden
    while not _stop and time.monotonic() < einde:
        time.sleep(0.25)
    return _stop


def start(*, versiebewaking: bool = False) -> int:
    while True:
        try:
            code = main(versiebewaking=versiebewaking)
        except Exception as error:  # noqa: BLE001 - elke onverwachte fout moet in het log staan
            log(f"Opstarten mislukt door een onverwachte fout ({type(error).__name__}).")
            code = 1
        if code != WACHT:
            break
        if wacht(HERCONTROLE):
            return 0
    if code:
        log("De container stopt over 60 seconden, zodat TrueNAS deze melding kan tonen.")
    return runtime.blijf_zichtbaar(code) if code else 0


if __name__ == "__main__":
    raise SystemExit(start())
