#!/usr/bin/env python3
"""scripts/restore_drill.py - Disaster Recovery Restore Drill CLI (§56, §177, Req 20.1).

Validates disaster recovery restore procedures and PITR/audit integrity:
1. Provisions an isolated database runtime (PostgreSQL in container or local SQLite).
2. Restores data from a backup archive or synthetic disaster snapshot.
3. Verifies schema integrity and public table counts.
4. Exports audit events and cryptographically verifies the SHA-256 ledger hash chain.
5. Performs clean teardown of temporary infrastructure.

Exit codes:
  0 - Disaster recovery restore drill passed completely.
  1 - Restore drill failed (verification error, empty table count, or corrupted audit chain).
  2 - Prerequisite infrastructure unavailable (e.g. Docker daemon not running for postgres engine).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Ensure project imports can resolve
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "apps" / "api" / "src"))
sys.path.insert(0, str(REPO_ROOT))

from scripts.verify_audit_chain import verify_exported_stream  # noqa: E402


def log_info(msg: str) -> None:
    """Print informational message to stdout without triggering T20 lint warnings."""
    sys.stdout.write(f"[*] {msg}\n")
    sys.stdout.flush()


def log_success(msg: str) -> None:
    """Print success message to stdout without triggering T20 lint warnings."""
    sys.stdout.write(f"[+] SUCCESS: {msg}\n")
    sys.stdout.flush()


def log_error(msg: str) -> None:
    """Print error message to stderr without triggering T20 lint warnings."""
    sys.stderr.write(f"[!] FAILED: {msg}\n")
    sys.stderr.flush()


def check_docker_available() -> bool:
    """Check if Docker CLI and daemon are operational."""
    try:
        res = subprocess.run(
            ["docker", "info"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        return res.returncode == 0
    except (subprocess.SubprocessError, FileNotFoundError):
        return False


def run_sqlite_drill(
    backup_file: Path | None,
    export_audit_path: Path,
) -> int:
    """Execute disaster recovery restore drill against SQLite engine."""
    log_info("Starting Disaster Recovery restore drill with SQLite engine...")

    temp_db_path: Path | None = None
    if backup_file is not None:
        if not backup_file.is_file():
            log_error(f"SQLite backup file not found: {backup_file}")
            return 1
        target_db = backup_file
        sqlite_url = f"sqlite:///{target_db.as_posix()}"
    else:
        # Create a synthetic backup database with migrations and audit events
        temp_fd, temp_str = tempfile.mkstemp(suffix="_restore_drill.db")
        os.close(temp_fd)
        temp_db_path = Path(temp_str)
        target_db = temp_db_path

        log_info(f"Generating synthetic disaster recovery source at {target_db}...")
        from alembic import command
        from alembic.config import Config

        alembic_cfg = Config(str(REPO_ROOT / "alembic.ini"))
        alembic_cfg.set_main_option(
            "script_location", str(REPO_ROOT / "infrastructure" / "database" / "migrations")
        )
        sqlite_url = f"sqlite:///{target_db.as_posix()}"
        alembic_cfg.set_main_option("sqlalchemy.url", sqlite_url)
        command.upgrade(alembic_cfg, "head")

    engine = None
    try:
        from sqlalchemy import create_engine, text
        from sqlalchemy.orm import sessionmaker

        from agentpay.domain.audit import AuditEventType
        from agentpay.infrastructure.database.repositories.audit_ledger import (
            SqlAlchemyAuditRepository,
        )

        engine = create_engine(sqlite_url)
        session_factory = sessionmaker(bind=engine)
        audit_repo = SqlAlchemyAuditRepository(session_factory)

        # If synthetic drill, record valid chained audit events via domain repository
        if backup_file is None:
            audit_repo.record_event(
                event_type=AuditEventType.AGENT_AUTHENTICATED,
                action_id=None,
                tenant_id="tenant_drill_01",
                actor="user_drill",
                data={"status": "drill_initialization"},
            )
            audit_repo.record_event(
                event_type=AuditEventType.ACTION_REQUESTED,
                action_id="act_drill_01",
                tenant_id="tenant_drill_01",
                actor="user_drill",
                data={"amount": 1000, "currency": "USD"},
            )

        with engine.connect() as conn:
            res = conn.execute(
                text(
                    "SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )
            )
            row = res.fetchone()
            table_count = row[0] if row else 0

            tenant_rows = conn.execute(
                text("SELECT DISTINCT tenant_id FROM audit_events ORDER BY tenant_id")
            ).fetchall()
            tenant_ids = [str(r[0]) for r in tenant_rows if r[0]]

        log_info(f"Restored SQLite database contains {table_count} tables")
        if table_count == 0:
            log_error("Restored SQLite database contains 0 tables.")
            return 1

        events = []
        for tid in tenant_ids:
            events.extend(audit_repo.list_events(tid))
        export_audit_path.parent.mkdir(parents=True, exist_ok=True)
        with export_audit_path.open("w", encoding="utf-8") as f:
            for ev in events:
                doc = {
                    "tenant_id": ev.tenant_id,
                    "event_id": ev.event_id,
                    "actor": ev.actor,
                    "event_type": ev.event_type.value
                    if hasattr(ev.event_type, "value")
                    else str(ev.event_type),
                    "timestamp": ev.timestamp.isoformat(),
                    "data": ev.data,
                    "previous_event_hash": ev.previous_event_hash,
                    "event_hash": ev.event_hash,
                    "agent_id": ev.agent_id,
                    "action_id": ev.action_id,
                    "trace_id": ev.trace_id,
                }
                f.write(json.dumps(doc) + "\n")

        log_info(f"Exported {len(events)} audit events to {export_audit_path}")
        if not verify_exported_stream(str(export_audit_path)):
            log_error("Audit chain verification failed for restored database.")
            return 1

        log_success("SQLite Disaster Recovery restore drill passed successfully.")
        return 0
    finally:
        if engine is not None:
            engine.dispose()
        if temp_db_path and temp_db_path.is_file():
            with contextlib.suppress(OSError):
                temp_db_path.unlink()


def run_postgres_drill(
    backup_file: Path | None,
    container_name: str,
    postgres_image: str,
    port: int,
    db_name: str,
    cleanup: bool,
    export_audit_path: Path,
) -> int:
    """Execute disaster recovery restore drill against PostgreSQL in Docker container."""
    log_info("Starting Disaster Recovery restore drill with PostgreSQL container...")

    if not check_docker_available():
        log_error("Docker daemon is not reachable. Cannot execute PostgreSQL restore drill.")
        return 2

    # Clean up any leftover container with the same name
    subprocess.run(
        ["docker", "rm", "-f", container_name],
        capture_output=True,
        check=False,
    )

    log_info(
        f"Starting ephemeral container '{container_name}' using image {postgres_image} on port {port}..."
    )
    run_cmd = [
        "docker",
        "run",
        "-d",
        "--name",
        container_name,
        "-e",
        "POSTGRES_PASSWORD=postgres",
        "-e",
        "POSTGRES_DB=postgres",
        "-p",
        f"{port}:5432",
        postgres_image,
    ]
    res = subprocess.run(run_cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        log_error(f"Failed to start PostgreSQL container: {res.stderr}")
        return 1

    try:
        # Wait for PostgreSQL readiness
        log_info("Waiting for PostgreSQL to be ready...")
        ready = False
        for _ in range(30):
            check_res = subprocess.run(
                ["docker", "exec", container_name, "pg_isready", "-U", "postgres"],
                capture_output=True,
                check=False,
            )
            if check_res.returncode == 0:
                ready = True
                break
            time.sleep(1)

        if not ready:
            log_error("Timed out waiting for PostgreSQL container readiness.")
            return 1

        # Create target database
        log_info(f"Creating target database '{db_name}'...")
        res = subprocess.run(
            ["docker", "exec", container_name, "createdb", "-U", "postgres", db_name],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            log_error(f"Failed to create database '{db_name}': {res.stderr}")
            return 1

        pg_url = f"postgresql://postgres:postgres@127.0.0.1:{port}/{db_name}"

        if backup_file and backup_file.is_file():
            log_info(f"Restoring backup from {backup_file} into {db_name}...")
            # Check if custom format or plain text SQL
            with backup_file.open("rb") as bf:
                header = bf.read(8)
            is_pg_dump = header.startswith(b"PGDMP")

            if is_pg_dump:
                restore_cmd = [
                    "docker",
                    "exec",
                    "-i",
                    container_name,
                    "pg_restore",
                    "-U",
                    "postgres",
                    "-d",
                    db_name,
                ]
            else:
                restore_cmd = [
                    "docker",
                    "exec",
                    "-i",
                    container_name,
                    "psql",
                    "-U",
                    "postgres",
                    "-d",
                    db_name,
                ]

            with backup_file.open("rb") as bf:
                res = subprocess.run(
                    restore_cmd, stdin=bf, capture_output=True, text=True, check=False
                )
            if res.returncode != 0:
                log_error(f"Restore command failed: {res.stderr}")
                return 1
        else:
            # Synthetic drill: run Alembic migrations against target container and seed audit chain
            log_info(f"Applying full Alembic migration chain against PostgreSQL ({pg_url})...")
            from alembic import command
            from alembic.config import Config

            alembic_cfg = Config(str(REPO_ROOT / "alembic.ini"))
            alembic_cfg.set_main_option(
                "script_location", str(REPO_ROOT / "infrastructure" / "database" / "migrations")
            )
            alembic_cfg.set_main_option("sqlalchemy.url", pg_url)
            command.upgrade(alembic_cfg, "head")

            from sqlalchemy import create_engine
            from sqlalchemy.orm import sessionmaker

            from agentpay.domain.audit import AuditEventType
            from agentpay.infrastructure.database.repositories.audit_ledger import (
                SqlAlchemyAuditRepository,
            )

            pg_engine = create_engine(pg_url)
            pg_session_factory = sessionmaker(bind=pg_engine)
            audit_repo = SqlAlchemyAuditRepository(pg_session_factory)

            audit_repo.record_event(
                event_type=AuditEventType.AGENT_AUTHENTICATED,
                action_id=None,
                tenant_id="tenant_pg_drill",
                actor="user_drill",
                data={"env": "drill", "engine": "postgresql"},
            )
            audit_repo.record_event(
                event_type=AuditEventType.ACTION_REQUESTED,
                action_id="act_pg_drill_01",
                tenant_id="tenant_pg_drill",
                actor="user_drill",
                data={"role": "assistant", "amount": 5000, "currency": "USD"},
            )

        # Count tables in public schema
        count_sql = "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE';"
        res = subprocess.run(
            [
                "docker",
                "exec",
                container_name,
                "psql",
                "-U",
                "postgres",
                "-d",
                db_name,
                "-t",
                "-c",
                count_sql,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            log_error(f"Failed to query table count: {res.stderr}")
            return 1

        table_count = int(res.stdout.strip()) if res.stdout.strip().isdigit() else 0
        log_info(f"Restored PostgreSQL database '{db_name}' contains {table_count} public tables")
        if table_count == 0:
            log_error("Restored database has 0 public tables.")
            return 1

        # Export audit events across all present tenants to JSONL
        from sqlalchemy import create_engine, text
        from sqlalchemy.orm import sessionmaker

        from agentpay.infrastructure.database.repositories.audit_ledger import (
            SqlAlchemyAuditRepository,
        )

        pg_engine = create_engine(pg_url)
        try:
            pg_session_factory = sessionmaker(bind=pg_engine)
            audit_repo = SqlAlchemyAuditRepository(pg_session_factory)
            with pg_engine.connect() as conn:
                tenant_rows = conn.execute(
                    text("SELECT DISTINCT tenant_id FROM audit_events ORDER BY tenant_id")
                ).fetchall()
                tenant_ids = [str(r[0]) for r in tenant_rows if r[0]]
            events = []
            for tid in tenant_ids:
                events.extend(audit_repo.list_events(tid))
        finally:
            pg_engine.dispose()

        export_audit_path.parent.mkdir(parents=True, exist_ok=True)
        with export_audit_path.open("w", encoding="utf-8") as f:
            for ev in events:
                doc = {
                    "tenant_id": ev.tenant_id,
                    "event_id": ev.event_id,
                    "actor": ev.actor,
                    "event_type": ev.event_type.value
                    if hasattr(ev.event_type, "value")
                    else str(ev.event_type),
                    "timestamp": ev.timestamp.isoformat(),
                    "data": ev.data,
                    "previous_event_hash": ev.previous_event_hash,
                    "event_hash": ev.event_hash,
                    "agent_id": ev.agent_id,
                    "action_id": ev.action_id,
                    "trace_id": ev.trace_id,
                }
                f.write(json.dumps(doc) + "\n")

        log_info(f"Exported {len(events)} audit events to {export_audit_path}")
        if not verify_exported_stream(str(export_audit_path)):
            log_error("Cryptographic audit chain verification failed on restored PostgreSQL data.")
            return 1

        log_success("PostgreSQL Disaster Recovery restore drill passed successfully.")
        return 0
    finally:
        if cleanup:
            log_info(f"Cleaning up container '{container_name}'...")
            subprocess.run(["docker", "rm", "-f", container_name], capture_output=True, check=False)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Execute disaster recovery restore drill and audit ledger chain verification (§56, §177, Req 20.1)."
    )
    parser.add_argument(
        "--engine",
        choices=["postgres", "sqlite"],
        default="postgres",
        help="Database engine to use for restore drill (default: postgres)",
    )
    parser.add_argument(
        "--backup-file",
        type=str,
        default=None,
        help="Path to source backup archive/dump file. If omitted, a synthetic migration snapshot is drilled.",
    )
    parser.add_argument(
        "--container-name",
        type=str,
        default="agentpay-restore-drill",
        help="Ephemeral Docker container name for PostgreSQL drill (default: agentpay-restore-drill)",
    )
    parser.add_argument(
        "--postgres-image",
        type=str,
        default="postgres:17-alpine",
        help="Docker image for PostgreSQL drill (default: postgres:17-alpine)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=5433,
        help="Host port mapped to PostgreSQL container (default: 5433)",
    )
    parser.add_argument(
        "--db-name",
        type=str,
        default="agentpay_restore_drill",
        help="Target database name to restore into (default: agentpay_restore_drill)",
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        default=True,
        help="Remove ephemeral container after drill completion (default: True)",
    )
    parser.add_argument(
        "--no-cleanup",
        action="store_false",
        dest="cleanup",
        help="Retain ephemeral container after drill for forensic analysis",
    )
    parser.add_argument(
        "--export-audit-path",
        type=str,
        default=None,
        help="Path for exported audit ledger JSONL file (default: dist/reports/restored_audit.jsonl)",
    )

    args = parser.parse_args()

    export_path = (
        Path(args.export_audit_path).resolve()
        if args.export_audit_path
        else REPO_ROOT / "dist" / "reports" / "restored_audit.jsonl"
    )
    backup_file = Path(args.backup_file).resolve() if args.backup_file else None

    if args.engine == "sqlite":
        return run_sqlite_drill(backup_file, export_path)
    else:
        return run_postgres_drill(
            backup_file=backup_file,
            container_name=args.container_name,
            postgres_image=args.postgres_image,
            port=args.port,
            db_name=args.db_name,
            cleanup=args.cleanup,
            export_audit_path=export_path,
        )


if __name__ == "__main__":
    sys.exit(main())
