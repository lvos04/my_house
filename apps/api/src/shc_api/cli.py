"""Command line: `shc-api serve|worker|migrate|backup|restore|verify-backup|restore-drill|rekey|
reset-password|herstelcode|maintenance`."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import gzip
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
import zlib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

log = logging.getLogger("shc.cli")

WORKER_ALIVE_S = 90  # a heartbeat younger than this means the worker is running


class MigrationError(Exception):
    """Migration refused or failed; the message is meant for the user (Dutch)."""


# S-P3-700 (EX15, ADR-0004 besluit 9): database van een nieuwere my_house-versie. Vaste tekst voor log, API en worker.
DATABASE_NIEUWER_CODE = "database_newer"
DATABASE_NIEUWER_TEKST = (
    "De database is van een nieuwere my_house-versie; kies in het formulier van de Custom App de bijpassende versie "
    "of zet de snapshot van vóór de update terug. Deze versie verandert niets aan de database. "
    "Bereid de snapshotkopie vóór de start van de vorige versie offline voor met "
    "shc-api prepare-connector-fallback uit de nieuwe versie. Tot exitcode 0 blijft de oude worker uit."
)
SCHEMA_NIEUWER_EXIT = 3  # exitcode van `shc-api migrate` bij een database van een nieuwere versie


def _revisie_tekst(rev: str) -> str:
    """A revision read from the database, safe for one log line or JSON field (printable, at most 64 chars)."""
    return "".join(c for c in rev if c.isprintable())[:64]


class SchemaNewerError(MigrationError):
    """The database has a revision that is not in this version's migration chain, so a newer my_house made it
    (S-P3-700). Raised before any dump, migration or write. Never downgrade automatically: `serve` starts the
    recovery mode (shc_api.herstel), `migrate` exits with SCHEMA_NIEUWER_EXIT."""

    def __init__(self, revision: str, newest_known: str) -> None:
        self.revision = _revisie_tekst(revision)
        self.newest_known = newest_known
        super().__init__(
            f"{DATABASE_NIEUWER_TEKST} (Databaserevisie {self.revision}; deze versie kent tot en met {newest_known}.)"
        )


def _passphrase(args) -> str:
    if getattr(args, "passphrase_stdin", False):
        return sys.stdin.readline().rstrip("\n")
    if args.passphrase_file:
        return Path(args.passphrase_file).read_text().strip()
    env = os.environ.get("SHC_BACKUP_PASSPHRASE")
    if env:
        return env
    return getpass.getpass("Wachtwoordzin back-up: ")


def _in_thread(fn):
    """Run `fn()` (which may call asyncio.run) in a fresh thread; works inside and outside an event loop."""
    out: list = []
    err: list[BaseException] = []

    def target():
        try:
            out.append(fn())
        except BaseException as exc:  # noqa: BLE001 - re-raised in the caller
            err.append(exc)

    t = threading.Thread(target=target)
    t.start()
    t.join()
    if err:
        raise err[0]
    return out[0]


# --- migrate ------------------------------------------------------------------------------------


def _libpq(url: str) -> tuple[str, str | None]:
    """SQLAlchemy URL -> (libpq URL without password, password)."""
    u = urlsplit(url.replace("+asyncpg", ""))
    pw = unquote(u.password) if u.password else None
    netloc = (u.username or "") + ("@" if u.username else "") + (u.hostname or "")
    if u.port:
        netloc += f":{u.port}"
    return urlunsplit((u.scheme, netloc, u.path, u.query, u.fragment)), pw


def _database_revision(conn) -> str | None:
    from sqlalchemy import text

    if conn.scalar(text("SELECT to_regclass('alembic_version')")) is None:
        return None
    return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one_or_none()


def current_revision(url: str | None = None) -> str | None:
    """The database's alembic revision, or None for an empty database."""
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from .config import get_settings

    async def q():
        engine = create_async_engine(url or get_settings().database_url, poolclass=NullPool, hide_parameters=True)
        try:
            async with engine.connect() as conn:
                return await conn.run_sync(_database_revision)
        finally:
            await engine.dispose()

    return _in_thread(lambda: asyncio.run(q()))


def _check_connector_rows(conn, *, read_only: bool = False) -> None:
    from sqlalchemy import text

    from .backup import BackupError
    from .connector_proof import (
        CANCELLED_UNDO,
        INCOMPLETE_PROOF,
        PREVIEWS,
        REFUSED,
        RESTORE_HISTORY,
        RESTORED,
        UNCHANGED,
        check_preview,
    )

    if read_only:
        if conn.scalar(text("""SELECT EXISTS (SELECT FROM settings WHERE value->>'format'='connector-0007'
                            AND key='connector_history:' || (value->'v'->>'id'))""")):
            raise MigrationError("Werk het connectorherstelbewijs bij op de oorspronkelijke installatie.")
    else:
        conn.execute(text(RESTORE_HISTORY))
    blocked = conn.scalar(text(f"""
        SELECT EXISTS (
            SELECT 1 FROM commands cmd LEFT JOIN connector_changes c
              ON cmd.id IN (c.command_id, c.rollback_command_id) OR c.rollback_from->'previous_attempts' ? cmd.id::text
            WHERE cmd.source = 'connector' AND cmd.status NOT IN ('cancelled', 'denied')
              AND (c.id IS NULL OR (
                  (jsonb_typeof(c.before->'controls') IS DISTINCT FROM 'object'
                   OR EXISTS (SELECT 1 FROM idempotency_keys k WHERE k.key = c.id AND k.scope = 'connector:voorstel'))
                  AND (({RESTORED}) OR ({UNCHANGED}) OR ({REFUSED}) OR ({CANCELLED_UNDO})) IS NOT TRUE
              ))
        )
    """))  # noqa: S608 - vaste bewijsvoorwaarden
    if blocked:
        raise MigrationError(
            "Apparaatherstel uit een eerdere versie staat open. Controleer de teruglezing van de vorige installatie."
        )
    if conn.scalar(text(INCOMPLETE_PROOF)):
        raise MigrationError("De vorige installatie bevat onvolledig connectorherstelbewijs.")
    try:
        for preview in conn.execute(text(PREVIEWS)).scalars():
            check_preview(preview)
    except BackupError as exc:
        raise MigrationError("De vorige installatie bevat onvolledig connectorherstelbewijs.") from exc


def _prepare_start(conn, url, revision, backup_dir, *, schema_change=False, pre_dump=True):
    from sqlalchemy import text

    from .connector_transition import cancel_for_version, foreign_work

    foreign = schema_change or foreign_work(conn)
    queued = conn.scalar(text("SELECT EXISTS (SELECT FROM commands WHERE source='connector' AND status='queued')"))
    if not foreign and not queued:
        _check_connector_rows(conn)
        return None
    # Een oudere installatie kan tussendoor een uitsluitend-lezen herstelstart hebben gemaakt.
    # Bij een nieuwe processtart kunnen we de continuïteit van een ongeclaimde opdracht dan niet bewijzen.
    cancel_for_version(conn, all_rights=foreign)
    return pre_migration_dump(url, revision, backup_dir) if pre_dump else None


async def check_connector_transition(revision: str | None, url: str | None = None) -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from . import backup as bk
    from .commissioning import LOCK_SQL
    from .config import get_settings

    if revision is None or bk._is_older(revision, "0007"):
        return
    engine = create_async_engine(url or get_settings().database_url, poolclass=NullPool, hide_parameters=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(LOCK_SQL))
            if await conn.scalar(text("SELECT version_num FROM alembic_version")) != revision:
                raise MigrationError("De databaserevisie is tijdens de start gewijzigd.")
            if await conn.scalar(text("SELECT value->'v' FROM settings WHERE key='migration_source_pause'")):
                await conn.run_sync(_check_connector_rows, read_only=True)
                return
            settings = get_settings()
            await conn.run_sync(_prepare_start, url or settings.database_url, revision, settings.backup_dir)
            await _prepare_connector_worker(conn)
    finally:
        await engine.dispose()


def _prepare_fallback(conn) -> str:
    from sqlalchemy import text

    from . import backup
    from .connector_proof import PROPOSAL_SCOPE
    from .connector_transition import OPEN_AFTER_SWITCH, cancel_for_version
    from .migration_source import check_database_fence

    revision = _database_revision(conn)
    if backup.schema_relation(revision) not in {"same", "older"}:
        raise MigrationError("De databaserevisie van de terugvalkopie is onbekend.")
    paused = conn.scalar(text("SELECT value->'v' FROM settings WHERE key='migration_source_pause'"))
    if paused:
        check_database_fence(conn)
    if backup._is_older(revision, "0007"):
        if conn.scalar(text("""SELECT EXISTS (SELECT FROM commands WHERE source='connector'
                              AND status IN ('queued','sending','sent'))""")):
            raise MigrationError("De terugvalkopie mist het connectorherstelbewijs.")
    elif paused:
        # De schrijftoegang blijft dicht, ook voor een UPDATE of DELETE die nul rijen raakt.
        _check_connector_rows(conn, read_only=True)
        if conn.scalar(text(f"""SELECT ({OPEN_AFTER_SWITCH}) OR
                       EXISTS (SELECT FROM idempotency_keys k WHERE {PROPOSAL_SCOPE})""")):  # noqa: S608 - vaste SQL
            raise MigrationError(
                "De gepauzeerde kopie bevat open connectorwerk. Bewaar de eindexport en beide opslagen. "
                "Hervat de oorspronkelijke bron na de vervaltijd met de worker gestopt. Maak daarna een "
                "nieuwe offline kopie en bereid die voor."
            )
    else:
        cancel_for_version(conn)
    return revision


async def prepare_connector_fallback(url: str, *, issue_receipt: bool = False) -> uuid.UUID | None:
    """Sluit de wachtrij in de offline kopie. De CLI geeft pas na de commit een terugval-ID uit."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from .commissioning import LOCK_SQL

    engine = create_async_engine(url, poolclass=NullPool, hide_parameters=True)
    receipt = uuid.uuid4() if issue_receipt else None
    try:
        async with engine.connect() as conn:
            if receipt:
                # Eén fysieke verbinding serialiseert herhaalde voorbereidingen tot en met de commit.
                # Een mislukte herkansing mag de eerdere vrijgave niet laten herleven.
                await conn.execute(text("SELECT pg_advisory_lock(hashtextextended('shc-terugval', 0))"))
                reset = await conn.scalar(text("""SELECT format('ALTER DATABASE %I RESET shc.terugval', d.datname)
                    FROM pg_database d JOIN pg_db_role_setting s ON d.oid=s.setdatabase
                    WHERE d.datname=current_database() AND s.setrole=0 AND EXISTS
                    (SELECT FROM unnest(s.setconfig) opt WHERE split_part(opt, '=', 1)='shc.terugval')"""))
                if reset:
                    await conn.exec_driver_sql(reset)
                await conn.commit()
            async with conn.begin():
                await conn.execute(text(LOCK_SQL))
                revision = await conn.run_sync(_prepare_fallback)
                if receipt:
                    from .terugval_start import KopieOnbekend, opslagidentiteit

                    try:
                        storage = await opslagidentiteit(conn, voorbereiden=True)
                    except KopieOnbekend as exc:
                        raise MigrationError(str(exc)) from exc
                    grant = await conn.scalar(text("""SELECT format('ALTER DATABASE %I SET shc.terugval = %L',
                        current_database(), CAST(:proof AS text))"""), {"proof": f"{receipt}:{revision}:{storage}"})
                    await conn.exec_driver_sql(grant)
        return receipt
    finally:
        await engine.dispose()


async def _prepare_connector_worker(conn) -> None:
    from sqlalchemy import text

    from .connector_changes import remember_proposal_fields
    from .connector_proof import REMEMBER_FIELDS

    await conn.execute(text(REMEMBER_FIELDS))
    await remember_proposal_fields(conn)


def _copy_migration_sql(source, destination) -> None:
    """Bewaar de oorspronkelijke rijen. Maak de terugvalkopie veilig vóór de importtransactie sluit."""
    from .connector_transition import FALLBACK_SQL

    end = b"\n-- PostgreSQL database dump complete\n"
    tail = b""
    keep = len(FALLBACK_SQL) + 512
    while block := source.read(1 << 20):
        data = tail + block
        if destination:
            destination.write(data[:-keep])
        tail = data[-keep:]
    pos = tail.rfind(end)
    if pos < len(tail) - 512 or pos < 0:
        raise MigrationError("De migratiedump bevat geen volledig SQL-archief.")
    if destination:
        destination.write(tail[:pos])
        if not tail[:pos].endswith(FALLBACK_SQL):
            destination.write(FALLBACK_SQL)
        destination.write(tail[pos:])


def verify_migration_dump(path: Path, output: Path | None = None) -> None:
    """Controleer de gecomprimeerde bytes én het einde van de SQL-dump vóór vrijgave."""
    checksum = path.with_name(path.name + ".sha256")
    try:
        with path.open("rb") as source:
            expected = checksum.read_text(encoding="ascii").rstrip("\n")
            if expected != f"{hashlib.file_digest(source, 'sha256').hexdigest()}  {path.name}":
                raise MigrationError("De SHA-256 van de migratiedump wijkt af.")
            source.seek(0)
            staging = tempfile.NamedTemporaryFile(dir=output.parent) if output else contextlib.nullcontext()
            with staging as dest, gzip.GzipFile(fileobj=source) as sql:
                _copy_migration_sql(sql, dest)
                if dest:
                    dest.flush()
                    os.fsync(dest.fileno())
                    os.link(dest.name, output)
    except (OSError, EOFError, UnicodeError, zlib.error) as exc:
        raise MigrationError("Controle of uitvoer van de migratiedump is mislukt.") from exc


def pre_migration_dump(url: str, revision: str, backup_dir: Path) -> Path:
    """Bewaar en verifieer een complete, unieke dump vóór de eerste schemawijziging."""
    exe = shutil.which("pg_dump")
    if not exe:
        raise MigrationError("pg_dump ontbreekt. De database is NIET bijgewerkt.")
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"pre-migrate-{revision}-{datetime.now(UTC):%Y%m%d-%H%M%S}-{uuid.uuid4().hex}.sql.gz"
    dsn, pw = _libpq(url)
    env = dict(os.environ)
    if pw:
        env["PGPASSWORD"] = pw
    try:
        with tempfile.TemporaryDirectory(dir=backup_dir, prefix=".pre-migrate-") as work:
            tmp = Path(work) / target.name
            with tmp.open("xb") as raw, tempfile.TemporaryFile(dir=work) as errors:
                os.fchmod(raw.fileno(), 0o600)
                with gzip.GzipFile(fileobj=raw, mode="wb") as out, subprocess.Popen(  # noqa: S603
                    [exe, "--no-owner", "--no-privileges", f"--dbname={dsn}"],
                    stdout=subprocess.PIPE, stderr=errors, env=env,
                ) as proc:
                    assert proc.stdout is not None
                    copy_error = None
                    with proc.stdout:
                        try:
                            _copy_migration_sql(proc.stdout, out)
                        except MigrationError as exc:
                            copy_error = exc
                    code = proc.wait()
                if code:
                    errors.seek(0)
                    reason = errors.read(300).decode(errors="replace").strip()
                    raise MigrationError(f"De database is NIET bijgewerkt. Melding van pg_dump: {reason or code}.")
                    if copy_error:
                        raise copy_error
                raw.flush()
                os.fsync(raw.fileno())
            sidecar = tmp.with_name(tmp.name + ".sha256")
            with tmp.open("rb") as source, sidecar.open("x", encoding="ascii") as checksum:
                checksum.write(f"{hashlib.file_digest(source, 'sha256').hexdigest()}  {target.name}\n")
                checksum.flush()
                os.fsync(checksum.fileno())
            verify_migration_dump(tmp)
            os.link(sidecar, backup_dir / sidecar.name)
            os.link(tmp, target)
            fd = os.open(backup_dir, os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    except OSError as exc:
        raise MigrationError(
            f"De automatische database-dump vóór de migratie kon niet worden geschreven ({exc}). "
            "De database is NIET bijgewerkt."
        ) from exc
    log.info("Database-dump vóór migratie: %s", target)
    return target


def migrate(url: str | None = None, *, backup_dir: Path | None = None, pre_dump: bool = True) -> Path | None:
    """Upgrade the database to the newest schema. When migrations are pending on an existing database,
    a pg_dump is made first (contract C11). A revision that is not in this version's migration chain (a newer
    my_house made the database) raises SchemaNewerError BEFORE the dump: no dump, no migration, no write
    (S-P3-700; compared with the migration chain, V-086). Errors propagate (MigrationError or the alembic error)."""
    from alembic import command
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from . import backup as bk
    from .commissioning import LOCK_SQL
    from .config import get_settings

    s = get_settings()
    target_url = url or s.database_url

    def upgrade(conn):
        current = _database_revision(conn)
        head = bk.head_revision()
        if current is not None and bk.schema_relation(current) == "newer":
            raise SchemaNewerError(current, head)
        dump = None
        if current is not None and not bk._is_older(current, "0007"):
            dump = _prepare_start(conn, target_url, current, backup_dir or s.backup_dir,
                                  schema_change=current != head, pre_dump=pre_dump)
        elif pre_dump and current is not None and current != head:
            dump = pre_migration_dump(target_url, current, backup_dir or s.backup_dir)
        command.upgrade(bk.alembic_config(connection=conn), "head")
        if current is not None and bk._is_older(current, "0007"):
            _check_connector_rows(conn)
        return dump

    async def run():
        engine = create_async_engine(target_url, poolclass=NullPool, hide_parameters=True)
        try:
            async with engine.begin() as conn:
                await conn.execute(text(LOCK_SQL))
                current = await conn.run_sync(_database_revision)
                if current == bk.head_revision() and await conn.scalar(text(
                    "SELECT value->'v' FROM settings WHERE key='migration_source_pause'"
                )):
                    from .migration_source import check_database_fence
                    await conn.run_sync(check_database_fence)
                    await conn.run_sync(_check_connector_rows, read_only=True)
                    return None
                dump = await conn.run_sync(upgrade)
                await _prepare_connector_worker(conn)
                return dump
        finally:
            await engine.dispose()

    return _in_thread(lambda: asyncio.run(run()))


# --- backup -------------------------------------------------------------------------------------


async def _backup(args) -> int:
    from . import backup as bk
    from .worker.backup_job import prefer_oom_kill

    # Started by the worker/API as a child process: an out-of-memory kill should hit this backup,
    # not the long-running worker or API in the same container (best effort).
    prefer_oom_kill()
    if args.auto:
        from .worker.backup_job import run_auto_backup

        dump = bool(getattr(args, "dump", False))
        result = await (run_auto_backup(dump=True) if dump else run_auto_backup())
        print(json.dumps(result, default=str) if args.json else f"Automatische back-up: {result.get('filename')}")
        return 0 if result.get("status") == "ok" else 1
    rid = uuid.UUID(args.record_id) if args.record_id else None
    try:
        if getattr(args, "dump", False):
            rec = await bk.run_db_dump(_passphrase(args), auto=False)
        else:
            rec = await bk.run_backup(_passphrase(args), not args.redact_secrets, record_id=rid)
    except bk.BackupError as e:
        if args.json:
            print(json.dumps({"status": "failed", "error": str(e)}))
        else:
            print(f"MISLUKT: {e}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(rec, default=str))
    else:
        print(f"Back-up gemaakt: {rec['filename']} ({rec['size_bytes']} bytes, sha256 {rec['sha256']})")
        if not rec.get("zigbee2mqtt_included"):
            print(f"  Zigbee2MQTT: {rec['detail'].get('zigbee2mqtt', {}).get('detail', 'niet opgenomen')}")
    return 0


async def _decrypt_dump(args) -> int:
    from . import backup as bk

    out = Path(args.out)
    try:
        n = await asyncio.to_thread(bk.decrypt_dump, Path(args.file), _passphrase(args), out)
    except bk.BackupError as e:
        print(f"MISLUKT: {e}", file=sys.stderr)
        return 2
    print(f"Database-dump ontsleuteld: {out} ({n} bytes, pg_dump custom format).")
    print(
        "Gebruik voor databaseherstel shc-api restore-dump met de versleutelde dump en --new-database. "
        "Bewaar de oorspronkelijke database en verwijder de ontsleutelde werkkopie na de controle."
    )
    return 0


async def restore_dump_database(
    archive: Path, passphrase: str | Callable[[], str], name: str, *, web: bool = False,
) -> None:
    """Publiceer een gecontroleerde dump uitsluitend onder een nieuwe databasenaam."""
    import asyncpg

    from . import backup as bk
    from .config import get_settings

    if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", name):
        raise bk.BackupError("Kies een nieuwe databasenaam met maximaal 63 kleine letters, cijfers en underscores.")
    cfg = get_settings()
    dsn, password = _libpq(cfg.database_url)
    parts = urlsplit(dsn)
    staging = "shc_import_" + uuid.uuid4().hex
    target = urlunsplit(parts._replace(path="/" + staging))
    env = dict(os.environ)
    if password is not None:
        env["PGPASSWORD"] = password
    admin = await asyncpg.connect(dsn, password=password, database="postgres")
    try:
        if await admin.fetchval("SELECT EXISTS (SELECT FROM pg_database WHERE datname=$1)", name):
            raise bk.BackupError("De doelnaam bestaat al. Kies een nieuwe database.")
        with tempfile.TemporaryDirectory(prefix="shc-dump-", dir=archive.parent if web else None) as work:
            dump = Path(work) / "herstel.pgdump"
            wachtzin = passphrase() if callable(passphrase) else passphrase
            await asyncio.to_thread(bk.decrypt_dump, archive, wachtzin, dump, vereis_herkomst=web)
            await admin.execute(f'CREATE DATABASE "{staging}" TEMPLATE template0')
            try:
                proc = await asyncio.create_subprocess_exec(
                    "pg_restore", "--single-transaction", "--no-owner", "--no-privileges",
                    "--dbname", target, str(dump), env=env, stderr=subprocess.DEVNULL,
                )
                try:
                    if await proc.wait():
                        raise bk.BackupError("De database-dump kon niet volledig worden teruggezet.")
                finally:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()
                db = await asyncpg.connect(target, password=password)
                try:
                    async with db.transaction():
                        for table in sorted(bk.CONNECTOR_LOCAL_TABLES):
                            if await db.fetchval("SELECT to_regclass($1) IS NOT NULL", "public." + table):
                                await db.execute(f'TRUNCATE TABLE public."{table}"')
                finally:
                    await db.close()
                staged_url = urlunsplit(urlsplit(cfg.database_url)._replace(path="/" + staging))
                await prepare_connector_fallback(staged_url)
                # PostgreSQL weigert ook een doelnaam die tijdens de import is ingenomen.
                await admin.execute(f'ALTER DATABASE "{staging}" RENAME TO "{name}"')
            except BaseException:
                await admin.execute(f'DROP DATABASE "{staging}"')
                raise
    except asyncpg.DuplicateDatabaseError as exc:
        raise bk.BackupError("De doelnaam bestaat al. Kies een nieuwe database.") from exc
    finally:
        await admin.close()


async def _restore_dump(args) -> int:
    from . import backup as bk

    try:
        await restore_dump_database(Path(args.file), lambda: _passphrase(args), args.new_database)
    except (bk.BackupError, MigrationError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"Dump teruggezet in de nieuwe database {args.new_database}. Controleer de inhoud vóór ingebruikname.")
    return 0


# --- restore ------------------------------------------------------------------------------------


def _print_manifest(v) -> None:
    from . import backup as bk

    m = v.manifest
    rel = bk.schema_relation(m.get("schema_revision"))
    rel_txt = {
        "same": "zelfde databaseversie",
        "older": "oudere databaseversie: wordt na herstel bijgewerkt",
        "newer": "NIEUWERE databaseversie: kan niet hersteld worden",
        "unknown": "onbekende databaseversie",
    }[rel]
    print(
        f"Back-up van {m['created_at']} (app {m.get('app_version')}, schema {m.get('schema_revision')}: {rel_txt}; "
        f"bestandsformaat {v.format_version})"
    )
    for t, info in m["tables"].items():
        print(f"  {t:24} {info['rows']:>10} records")
    if m.get("zigbee2mqtt_included"):
        print("  Zigbee2MQTT-gegevens aanwezig: herstel deze map vóór het starten van Zigbee2MQTT.")
    else:
        detail = (m.get("zigbee2mqtt") or {}).get("detail")
        print(f"  Geen (volledige) Zigbee2MQTT-gegevens{': ' + detail.rstrip('.') if detail else ''}.")
        print("  Zigbee-sensoren moeten mogelijk opnieuw gekoppeld worden.")
    if m.get("redacted") or not m.get("secrets_included", True):
        print("  Geredigeerde back-up: apparaatsleutels en wachtwoorden ontbreken (daarna reset-password nodig).")
    _print_key_check(v)


def _print_key_check(v) -> dict | None:
    """Verbeterlijst 22: do the device keys in the backup decrypt with this server's master key?
    Same check as the web upload (POST /system/restore/verify) and restore-drill."""
    from . import backup as bk

    try:
        c = bk.decrypt_check(v.summary.get("_integration_rows", []), settings=v.summary.get("_secret_settings", []))
    except RuntimeError as e:  # no SHC_SECRET_KEY(_FILE) in this shell
        print(f"  Apparaatsleutels niet gecontroleerd: {e}")
        return None
    except ValueError:  # SecretBox weigert een te korte sleutel; vaste tekst, nooit (een deel van) de sleutel
        print("  Apparaatsleutels niet gecontroleerd: SHC_SECRET_KEY is ongeldig (moet minimaal 32 tekens zijn).")
        return None
    if not c["total"]:
        print("  Apparaatsleutels: geen (geredigeerde back-up of niets gekoppeld).")
    else:
        print(f"  Apparaatsleutels: {c['ok']}/{c['total']} te ontsleutelen met de hoofdsleutel van deze server.")
    for n in c["failed"]:
        print(f"    NIET te ontsleutelen: {n}")
    for k, state in c.get("settings", {}).items():
        label = bk.SECRET_SETTING_LABELS.get(k, k)
        print(f"  Versleutelde instelling {label}: {'te ontsleutelen' if state == 'ok' else 'NIET te ontsleutelen'}.")
    if c["failed"]:
        print(
            "  Deze back-up is gemaakt met een andere hoofdsleutel (SHC_SECRET_KEY). Zet na het herstel de oude "
            "sleutel om met: shc-api rekey --old-key-file <bestand met de oude sleutel>, of koppel die apparaten "
            "opnieuw. Anders kan de worker die apparaten niet gebruiken."
        )
    if warning := bk.key_check_warning(c):
        print(f"  {warning}")
    return c


async def worker_running(url: str | None = None) -> tuple[bool, bool]:
    """(worker heartbeat is fresh, maintenance mode is on)."""
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    from .config import get_settings
    from .store import get_setting

    engine = create_async_engine(url or get_settings().database_url, poolclass=NullPool, hide_parameters=True)
    try:
        async with AsyncSession(engine) as db:
            hb = await get_setting(db, "worker_heartbeat")
            maint = bool(await get_setting(db, "maintenance", False))
    except Exception:
        return False, False
    finally:
        await engine.dispose()
    fresh = False
    if hb:
        try:
            fresh = datetime.now(UTC) - datetime.fromisoformat(hb) < timedelta(seconds=WORKER_ALIVE_S)
        except ValueError:
            fresh = False
    return fresh, maint


async def publish_status_now(url: str | None = None) -> None:
    """Best effort: tell open screens (status.updated) after a change made from the command line."""
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    from .config import get_settings
    from .views.status import publish_status

    engine = create_async_engine(url or get_settings().database_url, poolclass=NullPool, hide_parameters=True)
    try:
        async with AsyncSession(engine) as db:
            await publish_status(db)
            await db.commit()
    except Exception as exc:  # the change itself is done; only the notification failed
        log.warning("Status niet doorgegeven aan open schermen: %s", exc)
    finally:
        await engine.dispose()


async def set_maintenance(on: bool, url: str | None = None) -> None:
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    from .config import get_settings
    from .store import set_setting
    from .views.status import publish_status

    engine = create_async_engine(url or get_settings().database_url, poolclass=NullPool, hide_parameters=True)
    try:
        async with AsyncSession(engine) as db:
            await set_setting(db, "maintenance", on)
            await db.flush()
            await publish_status(db)  # open screens show "herstel/onderhoud bezig" at once
            await db.commit()
    finally:
        await engine.dispose()


def print_report(r: dict) -> None:
    print(f"Hersteld: {r['total_records']} records (schema {r['schema_from']} -> {r['schema_to']}).")
    d = r["dropped"]
    if d["tables"] or d["columns"] or d["rows_removed_by_migration"]:
        print("Niet (volledig) overgenomen:")
        for t, n in d["tables"].items():
            print(f"  tabel {t}: {n} records (bestaat niet in deze versie)")
        for t, cols in d["columns"].items():
            print(f"  {t}: kolommen {', '.join(cols)} (bestaan niet in deze versie)")
        for t, n in d["rows_removed_by_migration"].items():
            print(f"  {t}: {n} records opgeruimd door de database-update")
    if r.get("new_home_id"):
        print(f"Oude woning(en) gearchiveerd; nieuwe woning aangemaakt ({r['new_home_id']}).")
        drafts = r.get("drafts") or {}
        copied = [z["name"] for z in drafts.get("zones", []) if z.get("copied_to")]
        left = [z["name"] for z in drafts.get("zones", []) if not z.get("copied_to")]
        print(
            f"Als concept overgenomen: {drafts.get('profiles', 0)} comfortprofiel(en)"
            + (f", schema's van {', '.join(copied)} (zone staat uit tot 'Terug naar schema')" if copied else "")
            + "."
        )
        if left:
            print(f"  Niet overgenomen (geen zone met dezelfde naam): {', '.join(left)}.")


async def _restore(args, dry_run: bool) -> int:
    from . import backup as bk

    path = Path(args.file)
    pw = _passphrase(args)
    try:
        v = await asyncio.to_thread(bk.verify_file, path, pw)
    except bk.BackupError as e:
        print(f"GEWEIGERD: {e}", file=sys.stderr)
        return 2
    _print_manifest(v)
    try:
        bk.check_restorable(v.manifest)
    except bk.BackupError as e:
        print(f"GEWEIGERD: {e}", file=sys.stderr)
        return 2
    if dry_run:
        print("Controle geslaagd (er is niets gewijzigd).")
        return 0
    running, maint = await worker_running()
    if running and not maint:
        print(
            "GEWEIGERD: de worker draait nog. Stop hem eerst (docker compose stop worker) "
            "of zet onderhoudsmodus aan met: shc-api maintenance on",
            file=sys.stderr,
        )
        return 3
    from . import restore_control

    try:
        archive_id = str(await asyncio.to_thread(path.resolve))
        if not getattr(args, "rollback_id", None):
            preview = await restore_control.prepare(path, pw, args.mode, "cli", archive_id, v)
            print(json.dumps(preview["comparison"], ensure_ascii=False, indent=2))
            print("Bewaar de geverifieerde doelback-up. Bevestig deze vergelijking met --rollback-id "
                  f"{preview['comparison']['rollback_id']} --confirmation {preview['confirmation']}.")
            return 3
        guard = restore_control.approval(args.rollback_id, args.confirmation, args.mode, "cli", archive_id, path)
        extract_zigbee = args.z2m_dir and v.manifest.get("zigbee2mqtt_included")
        if extract_zigbee and await asyncio.to_thread(Path(args.z2m_dir).exists):
            raise bk.BackupError("Gebruik voor Zigbee2MQTT een nieuwe, afzonderlijke uitvoermap.")
    except (bk.BackupError, OSError) as exc:
        print(f"GEWEIGERD: {exc}", file=sys.stderr)
        return 2
    if not args.yes:
        prompt = "Alle huidige gegevens worden vervangen. Typ HERSTEL om door te gaan: "
        if (await asyncio.to_thread(input, prompt)).strip() != "HERSTEL":
            print("Afgebroken.")
            return 1
    try:
        migrate()
    except MigrationError as e:
        print(f"GEWEIGERD: {e}", file=sys.stderr)
        return 2
    from .commissioning import lock_commissioning
    from .db import sessionmaker
    from .logfilter import fouttekst

    key = restore_control.job_key(uuid.uuid4().hex)
    try:
        async with sessionmaker()() as db:
            await restore_control.recover(db)
            await lock_commissioning(db)
            owner = await restore_control.claim_worker()
            try:
                await restore_control.begin_job(db, key, args.mode, str(args.rollback_id))
                try:
                    if extract_zigbee:
                        target = Path(args.z2m_dir)
                        await asyncio.to_thread(target.mkdir, mode=0o700, parents=True, exist_ok=False)
                        files = await asyncio.to_thread(bk.extract_z2m, path, pw, target, v.manifest,
                                                        new_files_only=True)
                        print(f"Zigbee2MQTT: {files} bestanden teruggelezen in de nieuwe uitvoermap.")
                    restored = await bk.restore_file(path, pw, mode=args.mode, verified=v, guard=guard, job_key=key)
                    report = restored.as_dict()
                except Exception as exc:
                    job = await restore_control.job_record(db, key)
                    if job["state"] == "done":
                        # Ook een verloren antwoord na COMMIT heeft een duurzaam herkomstrapport.
                        report = job["report"]
                    else:
                        message = str(exc) if isinstance(exc, bk.BackupError) else fouttekst(exc)
                        await restore_control.fail_job(db, key, job, "mislukt", message)
                        await db.commit()
                        raise bk.BackupError(message) from exc
            finally:
                await restore_control.release_worker(owner)
    except bk.BackupError as exc:
        prefix = "MISLUKT" if extract_zigbee else "MISLUKT (er is niets gewijzigd)"
        print(f"{prefix}: {exc}", file=sys.stderr)
        return 2
    await publish_status_now()  # maintenance off, safe mode on
    print_report(report)
    print("Veilige modus staat AAN: bevestig de apparaten in de app.")
    return 0


# --- restore drill --------------------------------------------------------------------------------


async def restore_drill(path: Path, passphrase: str, *, keep: bool = False, verified=None) -> dict:
    """Restore into a temporary database, compare row counts and try to decrypt the integration
    credentials (and encrypted settings) with the CURRENT key. Never touches the real database."""
    import asyncpg
    from sqlalchemy import func, select, text
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    from . import backup as bk
    from .config import get_settings
    from .migration_inventory import catalog
    from .security import SecretBox
    from .store import SECRET_SETTINGS

    s = get_settings()
    v = verified or await asyncio.to_thread(bk.verify_file, path, passphrase)
    bk.check_restorable(v.manifest)
    base = urlsplit(s.database_url)
    name = f"shc_drill_{uuid.uuid4().hex[:10]}"
    admin_dsn, pw = _libpq(urlunsplit((base.scheme, base.netloc, "/postgres", "", "")))
    drill_url = urlunsplit((base.scheme, base.netloc, f"/{name}", base.query, ""))
    conn = await asyncpg.connect(admin_dsn, password=pw)
    try:
        await conn.execute(f'CREATE DATABASE "{name}"')
    finally:
        await conn.close()
    result: dict = {"database": name, "ok": False, "tables": {}, "credentials": {}, "settings": {}}
    try:
        await asyncio.to_thread(migrate, drill_url, pre_dump=False)
        report = await bk.restore_file(path, passphrase, url=drill_url, verified=v)
        result["report"] = report.as_dict()
        engine = create_async_engine(drill_url, poolclass=NullPool, hide_parameters=True)
        try:
            async with AsyncSession(engine) as db:
                actual = await (await db.connection()).run_sync(catalog)
                mismatches = []
                for t, info in v.manifest["tables"].items():
                    restored = report.counts.get(t)
                    table = actual.get(t)
                    final = (
                        (await db.execute(select(func.count()).select_from(table))).scalar_one()
                        if table is not None
                        else None
                    )
                    expected = info["rows"] - report.dropped["rows_removed_by_migration"].get(t, 0)
                    # the restore itself adds a few settings (safe mode, restore report)
                    same = final is None or final == expected or (t == "settings" and final >= expected)
                    ok = restored == info["rows"] and same
                    result["tables"][t] = {"backup": info["rows"], "restored": restored, "now": final, "ok": ok}
                    if not ok and t not in report.dropped["tables"]:
                        mismatches.append(t)
                box = SecretBox(s.resolved_secret_key())
                ok_n, bad = 0, []
                rows = (await db.execute(text("SELECT name, provider, credentials_enc FROM integrations"))).all()
                for r in rows:
                    if not r.credentials_enc:
                        continue
                    try:
                        box.decrypt(bytes(r.credentials_enc))
                        ok_n += 1
                    except Exception:
                        bad.append(f"{r.name} ({r.provider})")
                result["credentials"] = {"ok": ok_n, "failed": bad, "total": ok_n + len(bad)}
                sbad = []
                for key in SECRET_SETTINGS:
                    raw = (
                        await db.execute(text("SELECT value FROM settings WHERE key = :k"), {"k": key})
                    ).scalar_one_or_none()
                    if raw and raw.get("v"):
                        try:
                            import base64

                            box.decrypt(base64.b64decode(raw["v"]))
                            result["settings"][key] = "ok"
                        except Exception:
                            result["settings"][key] = "failed"
                            sbad.append(key)
                result["ok"] = not mismatches and not bad and not sbad
                result["mismatches"] = mismatches
                result["active_admin"] = bool(await db.scalar(text(
                    "SELECT EXISTS (SELECT 1 FROM users WHERE role = 'admin' AND NOT disabled)"
                )))
        finally:
            await engine.dispose()
    finally:
        if not keep:
            conn = await asyncpg.connect(admin_dsn, password=pw)
            try:
                await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            finally:
                await conn.close()
    return result


async def _restore_drill(args) -> int:
    from . import backup as bk

    try:
        r = await restore_drill(Path(args.file), _passphrase(args), keep=args.keep)
    except bk.BackupError as e:
        print(f"MISLUKT: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(r, default=str))
        return 0 if r["ok"] else 1
    print(f"Hersteloefening in tijdelijke database {r['database']}{' (bewaard)' if args.keep else ''}:")
    for t, info in r["tables"].items():
        mark = "ok" if info["ok"] else "VERSCHIL"
        print(f"  {t:24} back-up {info['backup']:>9}  hersteld {info['restored']!s:>9}  nu {info['now']!s:>9}  {mark}")
    c = r["credentials"]
    if c.get("total"):
        print(f"Apparaatsleutels: {c['ok']}/{c['total']} te ontsleutelen met de huidige sleutel.")
        for n in c["failed"]:
            print(f"  NIET te ontsleutelen: {n} (andere hoofdsleutel? gebruik shc-api rekey --old-key-file)")
    else:
        print("Apparaatsleutels: geen (geredigeerde back-up of niets gekoppeld).")
    for key, state in (r.get("settings") or {}).items():
        label = bk.SECRET_SETTING_LABELS.get(key, key)
        print(f"Versleutelde instelling {label}: {'te ontsleutelen' if state == 'ok' else 'NIET te ontsleutelen'}.")
    if warning := bk.key_check_warning({"settings_failed": [k for k, s in r.get("settings", {}).items() if s != "ok"]}):
        print(warning)
    print_report(r["report"])
    print("RESULTAAT: " + ("geslaagd" if r["ok"] else "NIET geslaagd"))
    return 0 if r["ok"] else 1


# --- rekey ------------------------------------------------------------------------------------------


def _decrypts(box, blob: bytes) -> bool:
    try:
        box.decrypt(blob)
    except Exception:
        return False
    return True


async def rekey(old_key: str, *, dry_run: bool = False, url: str | None = None) -> dict:
    """Re-encrypt integration credentials and encrypted settings from `old_key` to the current key."""
    import base64

    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    from .commissioning import lock_commissioning
    from .config import get_settings
    from .models import Integration
    from .security import SecretBox
    from .store import SECRET_SETTINGS, get_setting, set_setting

    s = get_settings()
    old, new = SecretBox(old_key), SecretBox(s.resolved_secret_key())
    out = {"rekeyed": [], "already_current": [], "failed": [], "settings": {}}
    engine = create_async_engine(url or s.database_url, poolclass=NullPool, hide_parameters=True)
    try:
        async with AsyncSession(engine) as db:
            await lock_commissioning(db)
            for integ in (await db.execute(select(Integration))).scalars():
                if not integ.credentials_enc:
                    continue
                label = f"{integ.name} ({integ.provider})"
                if _decrypts(new, integ.credentials_enc):
                    out["already_current"].append(label)
                    continue
                try:
                    data = old.decrypt(integ.credentials_enc)
                except Exception:
                    out["failed"].append(label)
                    continue
                integ.credentials_enc = new.encrypt(data)
                out["rekeyed"].append(label)
            for key in SECRET_SETTINGS:
                raw = await get_setting(db, key)
                if not raw:
                    continue
                blob = base64.b64decode(raw)
                if _decrypts(new, blob):
                    out["settings"][key] = "already_current"
                    continue
                try:
                    data = old.decrypt(blob)
                except Exception:
                    out["settings"][key] = "failed"
                    continue
                await set_setting(db, key, base64.b64encode(new.encrypt(data)).decode())
                out["settings"][key] = "rekeyed"
            if dry_run:
                await db.rollback()
            else:
                await db.commit()
    finally:
        await engine.dispose()
    return out


async def _rekey(args) -> int:
    old_key = (await asyncio.to_thread(Path(args.old_key_file).read_text)).strip()
    r = await rekey(old_key, dry_run=args.dry_run)
    print(f"Opnieuw versleuteld: {len(r['rekeyed'])}; al met de huidige sleutel: {len(r['already_current'])}.")
    for k, v in r["settings"].items():
        print(f"  instelling {k}: {v}")
    for n in r["failed"]:
        print(f"  NIET te ontsleutelen met de oude sleutel: {n} (koppel dit apparaat opnieuw)")
    if args.dry_run:
        print("Proefrun: er is niets opgeslagen.")
    failed = r["failed"] or any(v == "failed" for v in r["settings"].values())
    return 1 if failed else 0


# --- users -------------------------------------------------------------------------------------------


async def reset_password(username: str, password: str, url: str | None = None) -> dict:
    """New password; logs out all web sessions and revokes the user's paired phones."""
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    from .config import get_settings
    from .deps import revoke_access
    from .models import User
    from .security import MIN_PASSWORD_LENGTH, hash_password
    from .store import audit

    if len(password) < MIN_PASSWORD_LENGTH:
        raise SystemExit(f"Minimaal {MIN_PASSWORD_LENGTH} tekens.")
    engine = create_async_engine(url or get_settings().database_url, poolclass=NullPool, hide_parameters=True)
    try:
        async with AsyncSession(engine) as db:
            u = (await db.execute(select(User).where(User.username == username))).scalar_one_or_none()
            if not u:
                raise SystemExit("Gebruiker niet gevonden.")
            now = datetime.now(UTC)
            u.password_hash = hash_password(password)
            u.failed_logins = 0
            u.locked_until = None
            u.password_changed_at = now
            # Same helper as the API: ends sessions, revokes phones and publishes auth.revoked (in this
            # transaction), so every API process closes the user's open WebSockets at once.
            sessions, phones = await revoke_access(db, u.id, reason="password_reset")
            await audit(db, "cli", "password_reset", username, sessions=sessions, phones_revoked=phones)
            await db.commit()
    finally:
        await engine.dispose()
    return {"sessions": sessions, "phones_revoked": phones}


async def _reset_password(args) -> int:
    if args.password_stdin:
        pw = sys.stdin.readline().rstrip("\n")
    else:
        pw = getpass.getpass("Nieuw wachtwoord: ")
    r = await reset_password(args.username, pw)
    print(
        f"Wachtwoord gewijzigd; {r['sessions']} sessie(s) afgemeld en "
        f"{r['phones_revoked']} gekoppelde telefoon(s) ingetrokken (opnieuw koppelen via QR)."
    )
    return 0


async def recovery_code(url: str | None = None) -> str | None:
    """One-time code for the only admin (POST /auth/recover); None without exactly one active admin."""
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    from .config import get_settings
    from .routers.auth import issue_recovery_code

    engine = create_async_engine(url or get_settings().database_url, poolclass=NullPool, hide_parameters=True)
    try:
        async with AsyncSession(engine) as db:
            try:
                code = await issue_recovery_code(db)
            except LookupError:
                return None
            await db.commit()
    finally:
        await engine.dispose()
    return code


async def _recovery_code(args) -> int:
    code = await recovery_code()
    if code is None:
        print("Geen herstelcode: dit kan alleen als er precies één actieve beheerder is. Een andere beheerder "
              "kan je wachtwoord opnieuw instellen bij Account › Gebruikers.", file=sys.stderr)
        return 2
    # Only on this terminal: never through logging, the audit log or a notification.
    print(f"Herstelcode: {code}")
    print("Eenmalig en 15 minuten geldig. Kies op het inlogscherm 'Wachtwoord vergeten?' en vul de code in.")
    print("Daarna zijn alle sessies en gekoppelde telefoons van de beheerder afgemeld.")
    return 0


async def _maintenance(args) -> int:
    if args.state == "status":
        running, maint = await worker_running()
        print(f"Onderhoudsmodus: {'aan' if maint else 'uit'}; worker: {'actief' if running else 'niet actief'}.")
        return 0
    await set_maintenance(args.state == "on")
    print("Onderhoudsmodus " + ("AAN: de worker pauzeert zijn werk." if args.state == "on" else "UIT."))
    return 0


# --- entry point -----------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="shc-api")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--host", default="0.0.0.0")  # noqa: S104 (inside container)
    s.add_argument("--port", type=int, default=8000)
    sub.add_parser("worker")
    sub.add_parser("migrate")
    sub.add_parser("prepare-connector-fallback", help="sluit de connectorwachtrij in een offline terugvalkopie")
    b = sub.add_parser("backup")
    b.add_argument("--passphrase-file")
    b.add_argument("--passphrase-stdin", action="store_true")
    b.add_argument("--redact-secrets", action="store_true")
    b.add_argument("--auto", action="store_true", help="automatische back-up met de instellingen uit de app")
    b.add_argument("--record-id")
    b.add_argument("--json", action="store_true")
    b.add_argument(
        "--dump",
        action="store_true",
        help="versleutelde database-dump (pg_dump) in plaats van de volledige export (zonder Zigbee2MQTT)",
    )
    dd = sub.add_parser("decrypt-dump", help="ontsleutel een database-dump (.shcdump) voor pg_restore")
    dump = sub.add_parser("restore-dump", help="zet een gecontroleerde dump in een nieuwe database")
    dump.add_argument("file")
    dump.add_argument("--new-database", required=True)
    dump.add_argument("--passphrase-file")
    dump.add_argument("--passphrase-stdin", action="store_true")
    check = sub.add_parser("verify-migration-dump", help="controleer SHA-256 en inhoud van een pre-migratiedump")
    check.add_argument("file", type=Path)
    check.add_argument("--out", type=Path, help="schrijf de gecontroleerde SQL naar een nieuw bestand")
    dd.add_argument("file")
    dd.add_argument("--out", required=True, help="pad voor het pg_dump-archief (custom format)")
    dd.add_argument("--passphrase-file")
    dd.add_argument("--passphrase-stdin", action="store_true")
    for name in ("restore", "verify-backup"):
        r = sub.add_parser(name)
        r.add_argument("file")
        r.add_argument("--passphrase-file")
        r.add_argument("--passphrase-stdin", action="store_true")
        r.add_argument("--z2m-dir")
        r.add_argument("--yes", action="store_true")
        r.add_argument("--rollback-id", type=uuid.UUID)
        r.add_argument("--confirmation")
        r.add_argument("--mode", choices=["same_home", "new_home"], default="same_home")
    d = sub.add_parser("restore-drill")
    d.add_argument("file")
    d.add_argument("--passphrase-file")
    d.add_argument("--passphrase-stdin", action="store_true")
    d.add_argument("--keep", action="store_true", help="tijdelijke database niet verwijderen")
    d.add_argument("--json", action="store_true")
    k = sub.add_parser("rekey")
    k.add_argument("--old-key-file", required=True)
    k.add_argument("--dry-run", action="store_true")
    rp = sub.add_parser("reset-password")
    rp.add_argument("username")
    rp.add_argument("--password-stdin", action="store_true")
    sub.add_parser("herstelcode", help="eenmalige herstelcode voor de enige beheerder (wachtwoord vergeten)")
    m = sub.add_parser("maintenance")
    m.add_argument("state", choices=["on", "off", "status"])
    return ap


def main(argv: list[str] | None = None) -> None:
    import asyncpg
    from sqlalchemy.exc import DBAPIError

    from .logfilter import fouttekst, install_last_resort_filter, install_log_filter, uvicorn_log_config

    args = build_parser().parse_args(argv)
    if args.cmd == "prepare-connector-fallback":
        from sqlalchemy.exc import SQLAlchemyError

        from .config import get_settings

        if not os.environ.get("SHC_DATABASE_URL"):
            print("Stel SHC_DATABASE_URL in voor de offline kopie. De oude worker blijft uit.", file=sys.stderr)
            raise SystemExit(2)
        try:
            receipt = asyncio.run(prepare_connector_fallback(get_settings().database_url, issue_receipt=True))
        except MigrationError as exc:
            print(f"Voorbereiding geweigerd. {exc} De oude worker blijft uit.", file=sys.stderr)
            raise SystemExit(2) from exc
        except (OSError, ValueError, SQLAlchemyError, asyncpg.PostgresError):
            print("De offline kopie kon niet worden gecontroleerd. De oude worker blijft uit.", file=sys.stderr)
            raise SystemExit(2) from None
        print("De terugvalkopie is gecontroleerd. Ongeclaimde connectoropdrachten zijn geannuleerd.")
        print(f"Terugval-ID: {receipt}")
        return
    if args.cmd == "verify-migration-dump":
        try:
            verify_migration_dump(args.file, args.out)
        except MigrationError as exc:
            print(str(exc), file=sys.stderr)
            raise SystemExit(1) from exc
        return
    herstel: SchemaNewerError | None = None
    if args.cmd in ("serve", "migrate"):
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
        install_log_filter()  # vangnet: geen DETAIL van PostgreSQL in de log (KLEIN-37)
        try:
            migrate()
        except SchemaNewerError as e:  # S-P3-700: geen dump, geen migratie, geen herstartlus
            print(f"Database-update geweigerd: {e}", file=sys.stderr)
            if args.cmd == "migrate":
                raise SystemExit(SCHEMA_NIEUWER_EXIT) from e
            herstel = e
        except MigrationError as e:
            print(f"Database-update geweigerd: {e}", file=sys.stderr)
            raise SystemExit(2) from e
        except Exception as e:  # een databasefout zonder DETAIL van PostgreSQL (KLEIN-39)
            print(f"Database-update mislukt: {e.__class__.__name__}: {fouttekst(e)}", file=sys.stderr)
            raise SystemExit(2) from e
    if args.cmd == "serve":
        import uvicorn

        from .config import get_settings

        app: object = "shc_api.main:app"
        if herstel is not None:
            from .herstel import HerstelApp

            print(
                "Herstelmodus: de API beantwoordt alleen /api/v1/health en /api/v1/system/recovery; "
                "al het andere geeft 503. De database wordt niet gebruikt.",
                file=sys.stderr,
            )
            app = HerstelApp(herstel.revision, herstel.newest_known)
        uvicorn.run(
            app,
            host=args.host,
            port=args.port,
            proxy_headers=True,
            forwarded_allow_ips=get_settings().forwarded_allow_ips,
            log_config=uvicorn_log_config(),  # uvicorn's own config plus the DETAIL filter (KLEIN-37)
        )
        return
    if args.cmd == "migrate":
        return
    if args.cmd == "worker":
        from .worker import run

        asyncio.run(run())
        return
    handlers = {
        "backup": _backup,
        "restore": lambda a: _restore(a, dry_run=False),
        "verify-backup": lambda a: _restore(a, dry_run=True),
        "restore-drill": _restore_drill,
        "rekey": _rekey,
        "reset-password": _reset_password,
        "herstelcode": _recovery_code,
        "maintenance": _maintenance,
        "decrypt-dump": _decrypt_dump,
        "restore-dump": _restore_dump,
    }
    install_last_resort_filter()  # vangnet: deze commando's loggen via logging.lastResort (KLEIN-53)
    try:
        code = asyncio.run(handlers[args.cmd](args))
    except (DBAPIError, asyncpg.PostgresError) as e:  # zonder traceback en DETAIL van PostgreSQL (KLEIN-53)
        print(f"Opdracht {args.cmd} mislukt: {e.__class__.__name__}: {fouttekst(e)}", file=sys.stderr)
        raise SystemExit(1) from e  # dezelfde exitcode als een onafgevangen fout
    if code:
        raise SystemExit(code)


if __name__ == "__main__":
    main()
