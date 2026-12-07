"""Exercise encrypted backup header checks with synthetic local test doubles."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = next(
    root for root in (Path(__file__).resolve().parents[2], Path("/workspace"))
    if (root / "docker-compose.yml").is_file()
)


@pytest.fixture
def backup_harness(tmp_path: Path) -> dict:
    project = tmp_path / "project"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    for name in ("backup-postgres.sh", "backup-secrets.sh"):
        shutil.copyfile(ROOT / "scripts" / name, scripts / name)

    source_file = tmp_path / "synthetic.env"
    source_file.write_text("SYNTHETIC_BACKUP_TEST=1\n")
    source_dir = tmp_path / "synthetic-secrets"
    source_dir.mkdir()
    (source_dir / "synthetic.txt").write_text("synthetic backup input\n")
    recipients = tmp_path / "recipients.txt"
    recipients.write_text("age1syntheticrecipient\n")
    backup_dir = tmp_path / "backups"

    bindir = tmp_path / "bin"
    bindir.mkdir()
    # The backup runtime uses GNU coreutils; backend test images use BusyBox,
    # whose mktemp does not accept a suffix after the template's X characters.
    (bindir / "mktemp").write_text(
        "#!/usr/bin/env python3\n"
        "import os, pathlib, sys, tempfile\n"
        "template = pathlib.Path(sys.argv[1])\n"
        "prefix, suffix = template.name.split('XXXXXX')\n"
        "fd, path = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=template.parent)\n"
        "os.close(fd)\n"
        "print(path)\n"
    )
    (bindir / "pg_dump").write_text(
        "#!/bin/sh\n"
        "printf 'synthetic postgres dump\\n'\n"
        "exit \"${PG_DUMP_EXIT:-0}\"\n"
    )
    (bindir / "tar").write_text(
        "#!/bin/sh\n"
        "printf 'synthetic tar stream\\n'\n"
        "exit \"${TAR_EXIT:-0}\"\n"
    )
    (bindir / "age").write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "sys.stdin.buffer.read()\n"
        "header = (b'age-encryption.org/v1\\n' if os.environ.get('HEADER_VALID', '1') == '1' "
        "else b'invalid-encryption-header\\n')\n"
        "sys.stdout.buffer.write(header + b'synthetic-ciphertext' * 8)\n"
    )
    (bindir / "dd").write_text(
        "#!/usr/bin/env python3\n"
        "import os, select, signal, sys\n"
        "signal.signal(signal.SIGPIPE, signal.SIG_DFL)\n"
        "path = next(arg[3:] for arg in sys.argv[1:] if arg.startswith('if='))\n"
        "payload = open(path, 'rb').read(64)\n"
        "split = payload.find(b'\\n') + 1\n"
        "os.write(1, payload[:split])\n"
        "poller = select.poll()\n"
        "poller.register(1, select.POLLERR | select.POLLHUP)\n"
        "poller.poll(1000)\n"
        "os.write(1, payload[split:])\n"
        "sys.exit(int(os.environ.get('DD_EXIT', '0')))\n"
    )
    for tool in bindir.iterdir():
        tool.chmod(0o700)

    return {
        "backup_dir": backup_dir,
        "env": {
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "BACKUP_DIR": str(backup_dir),
            "BACKUP_AGE_RECIPIENTS_FILE": str(recipients),
            "AGE_BIN": "age",
            "HEADER_VALID": "1",
            "BACKUP_PGHOST": "synthetic-postgres",
            "SECRETS_SOURCE_FILE": str(source_file),
            "SECRETS_SOURCE_DIR": str(source_dir),
        },
        "scripts": scripts,
    }


def invoke(harness: dict, script: str, **environment: str) -> subprocess.CompletedProcess:
    env = {**harness["env"], **environment}
    return subprocess.run(
        ["bash", str(harness["scripts"] / script)],
        cwd=harness["scripts"].parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


@pytest.mark.parametrize("script", ["backup-postgres.sh", "backup-secrets.sh"])
def test_backup_accepts_valid_header_without_closing_producer_pipe_early(
    backup_harness: dict, script: str,
) -> None:
    result = invoke(backup_harness, script)

    assert result.returncode == 0, result.stderr
    published = list(backup_harness["backup_dir"].glob("calograph-*.age"))
    assert len(published) == 1
    assert Path(f"{published[0]}.sha256").is_file()


@pytest.mark.parametrize("script", ["backup-postgres.sh", "backup-secrets.sh"])
def test_backup_rejects_invalid_header_without_publishing_files(
    backup_harness: dict, script: str,
) -> None:
    result = invoke(backup_harness, script, HEADER_VALID="0")

    assert result.returncode != 0
    assert "valid age header" in result.stderr
    assert list(backup_harness["backup_dir"].iterdir()) == []


@pytest.mark.parametrize("script", ["backup-postgres.sh", "backup-secrets.sh"])
def test_backup_rejects_header_reader_failure_without_publishing_files(
    backup_harness: dict, script: str,
) -> None:
    result = invoke(backup_harness, script, DD_EXIT="23")

    assert result.returncode != 0
    assert "valid age header" in result.stderr
    assert list(backup_harness["backup_dir"].iterdir()) == []


def test_postgres_backup_keeps_real_producer_failure_under_pipefail(
    backup_harness: dict,
) -> None:
    result = invoke(backup_harness, "backup-postgres.sh", PG_DUMP_EXIT="23")

    assert result.returncode != 0
    assert "valid age header" not in result.stderr
    assert list(backup_harness["backup_dir"].iterdir()) == []


def test_secrets_backup_keeps_real_producer_failure_under_pipefail(
    backup_harness: dict,
) -> None:
    result = invoke(backup_harness, "backup-secrets.sh", TAR_EXIT="23")

    assert result.returncode != 0
    assert "valid age header" not in result.stderr
    assert list(backup_harness["backup_dir"].iterdir()) == []
