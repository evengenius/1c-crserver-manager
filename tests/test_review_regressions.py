#!/usr/bin/env python3
"""Dependency-free regression tests; never execute the manager's entrypoint.

Only selected function definitions are loaded into a child Bash. systemctl,
chown, sleep, user discovery, and the interactive repository selector are
stubbed. Hard-coded /tmp/crserver-tar.log is relocated to each test's private
directory. Actual file operations and tar/gzip run ONLY on temporary test data.
The TCP tests use loopback or invalid host names, never an external service.
"""
from __future__ import annotations

import io
import fcntl
import os
from pathlib import Path
import pty
import re
import shlex
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time
import unittest

SOURCE_PATH = Path(os.environ.get("CRSERVER_SCRIPT", Path(__file__).resolve().parents[1] / "crserver-manager.sh"))
SOURCE = SOURCE_PATH.read_text(encoding="utf-8")


def function(name: str) -> str:
    match = re.search(rf"^{re.escape(name)}\(\) \{{\n.*?^\}}(?=\n|$)", SOURCE, re.MULTILINE | re.DOTALL)
    if not match:
        raise AssertionError(f"Function not found: {name} in {SOURCE_PATH}")
    return match[0]


MOCKS = r'''
log_info() { :; }
log_warn() { :; }
log_step() { :; }
log_error() { printf '%s\n' "$*" >&2; }
get_primary_ip() { printf '%s\n' 127.0.0.1; }
detect_1c_user() { SVC_USER=''; SVC_GROUP=''; }
_select_repo_interactive() { repo_chosen="${SELECTED_REPO:-repo}"; }
sleep() { :; }
chown() { printf 'chown\n' >> "$CALL_LOG"; }
systemctl() {
    printf '%s\n' "$*" >> "$CALL_LOG"
    case "$1" in
        is-active) return "${ACTIVE_RC:-0}" ;;
        stop) return "${STOP_RC:-0}" ;;
        start) return "${START_RC:-0}" ;;
        *) return 99 ;;
    esac
}
'''
COMMON = ["_trim_ws", "validate_repo_name", "instance_name_valid", "validate_restore_archive",
          "with_instance_lock", "restore_full_archive", "restore_repository_archive", "_do_backup_locked",
          "_do_repo_backup_locked", "_do_repo_restore_locked", "_do_repo_rename_locked",
          "_do_repo_delete_locked"]


class RegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="crserver-regression-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repos = self.root / "repositories"
        self.repo = self.repos / "repo"
        self.repo.mkdir(parents=True)
        (self.repo / "marker.txt").write_text("original", encoding="utf-8")
        self.backups = self.root / "backups"
        self.backups.mkdir()
        self.instances = self.root / "instances"
        self.instances.mkdir()
        self.marker = self.root / "command-executed"
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("BASH_ENV", "ENV") and not k.startswith("BASH_FUNC_")}
        self.env.update(TEST_ROOT=str(self.root), INST_REPO_DIR=str(self.repos),
                        BACKUP_DIR=str(self.backups), INSTANCES_DIR=str(self.instances),
                        INST_NAME="prod", INST_PORT="1542", CALL_LOG=str(self.root / "calls.log"),
                        PROBE_MARKER=str(self.marker), LC_ALL="C", NO_COLOR="1",
                        CRSERVER_LOCK_DIR=str(self.root / "locks"))
        # Avoid contacting the host's syslog from a generated cron script.
        binary_dir = self.root / "bin"
        binary_dir.mkdir()
        logger = binary_dir / "logger"
        logger.write_text("#!/bin/sh\nexit 0\n")
        logger.chmod(0o755)
        self.env["PATH"] = str(binary_dir) + os.pathsep + self.env.get("PATH", "/usr/bin:/bin")
        # Cron executes a standalone script (not Bash functions), so it needs
        # a subprocess-level systemctl mock; the in-shell MOCKS above are used
        # for the interactive functions and CLI helpers.
        systemctl = binary_dir / "systemctl"
        systemctl.write_text(r'''#!/bin/bash
printf '%s\n' "$*" >> "$CALL_LOG"
case "$1" in
    is-active) exit "${ACTIVE_RC:-0}" ;;
    stop) exit "${STOP_RC:-0}" ;;
    start) exit "${START_RC:-0}" ;;
    *) exit 99 ;;
esac
''')
        systemctl.chmod(0o755)

    def run_shell(self, names: list[str], code: str, *, data: str = "", tty: bool = False,
                  extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        definitions = "\n\n".join(function(name) for name in dict.fromkeys(COMMON + names))
        definitions = definitions.replace("/tmp/crserver-tar.log", '"${TEST_ROOT}/tar.log"')
        script = "set -euo pipefail\n" + definitions + "\n" + MOCKS + "\n" + code
        env = self.env | (extra or {})
        if not tty:
            return subprocess.run(["bash", "-c", script], input=data, text=True, capture_output=True,
                                  env=env, cwd=self.root, timeout=10)
        master, slave = pty.openpty()
        try:
            result = subprocess.run(["bash", "-c", script], input=data, text=True, stdout=slave,
                                    stderr=subprocess.PIPE, env=env, cwd=self.root, timeout=10)
        finally:
            os.close(slave)
            os.close(master)
        return subprocess.CompletedProcess(result.args, result.returncode, "", result.stderr)

    def archive_call(self, overrides: str = "", target: str = "repo", *, tty: bool = False,
                     output: str = "copy.tar.gz") -> subprocess.CompletedProcess[str]:
        call = (overrides + f'\nif make_tar_archive "$TEST_ROOT/{output}" "$INST_REPO_DIR" '
                + shlex.quote(target) + ' "$TEST_ROOT/archive.log"; then exit 0; else exit $?; fi')
        return self.run_shell(["make_tar_archive"], call, tty=tty)

    def assert_archive_data(self, path: Path, member: str = "repo/marker.txt", value: bytes = b"original") -> None:
        with tarfile.open(path, "r:gz") as archive:
            stream = archive.extractfile(member)
            self.assertIsNotNone(stream)
            self.assertEqual(stream.read(), value)

    def test_archive_roundtrip_non_tty(self) -> None:
        result = self.archive_call()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_archive_data(self.root / "copy.tar.gz")

    def test_archive_roundtrip_tty(self) -> None:
        result = self.archive_call("pv() { cat; }", tty=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_archive_data(self.root / "copy.tar.gz")

    def test_archive_rejects_missing_source(self) -> None:
        result = self.archive_call(target="missing")
        self.assertNotEqual(result.returncode, 0, "Missing source reported as a successful backup")

    def test_archive_reports_gzip_failure(self) -> None:
        result = self.archive_call("pv() { cat; }\ngzip() { cat >/dev/null; return 42; }", tty=True)
        self.assertEqual(result.returncode, 42, result.stderr)

    def test_archive_reports_pv_failure(self) -> None:
        result = self.archive_call("pv() { cat; return 23; }", tty=True)
        self.assertEqual(result.returncode, 23, result.stderr)

    def test_archive_reports_tar_failure(self) -> None:
        result = self.archive_call("pv() { cat; }\ntar() { return 17; }", tty=True)
        self.assertEqual(result.returncode, 17, result.stderr)

    def test_archive_reports_du_failure(self) -> None:
        result = self.archive_call("pv() { cat; }\ndu() { return 19; }", tty=True)
        self.assertEqual(result.returncode, 19, result.stderr)

    def test_archive_handles_leading_hyphen(self) -> None:
        shutil.copytree(self.repo, self.repos / "-repo")
        result = self.archive_call(target="-repo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_archive_data(self.root / "copy.tar.gz", "-repo/marker.txt")

    def test_valid_ipv4_and_cidr(self) -> None:
        for value in ("0.0.0.0", "127.0.0.1", "255.255.255.255", "10.20.30.40/0", "10.20.30.40/32"):
            with self.subTest(value=value):
                result = self.run_shell(["validate_ip"], "validate_ip " + shlex.quote(value))
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_invalid_ipv4_and_cidr(self) -> None:
        for value in ("", "1.2.3", "256.1.1.1", "01.2.3.4", "1.2.3.4/33", "1.2.3.4/-1", "1.2.3.4/1/2", "1.2.3.4;id"):
            with self.subTest(value=value):
                result = self.run_shell(["validate_ip"], "validate_ip " + shlex.quote(value))
                self.assertNotEqual(result.returncode, 0)

    def test_ip_octet_integer_overflow_is_rejected(self) -> None:
        result = self.run_shell(["validate_ip"], "validate_ip 18446744073709551616.0.0.1")
        self.assertNotEqual(result.returncode, 0)

    def test_cidr_integer_overflow_is_rejected(self) -> None:
        result = self.run_shell(["validate_ip"], "validate_ip 1.2.3.4/18446744073709551616")
        self.assertNotEqual(result.returncode, 0)

    def test_cidr_leading_zero_is_rejected(self) -> None:
        result = self.run_shell(["validate_ip"], "validate_ip 1.2.3.4/024")
        self.assertNotEqual(result.returncode, 0)

    def test_cidr_invalid_octal_does_not_raise_arithmetic_diagnostic(self) -> None:
        result = self.run_shell(["validate_ip"], "validate_ip 1.2.3.4/08")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "")

    def make_config(self, path: Path) -> None:
        path.write_text('VERSION="8.3.25.1000"\nREPO_PORT="1542"\nREPO_DIR="/var/1c/repo-test"\nLOG_DIR="/var/log/1c/test"\n')

    def test_instance_exists_accepts_valid_name(self) -> None:
        self.make_config(self.instances / "prod.conf")
        result = self.run_shell(["instance_exists"], 'instance_exists prod')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_instance_exists_rejects_parent_traversal(self) -> None:
        self.make_config(self.root / "outside.conf")
        result = self.run_shell(["instance_exists"], 'instance_exists ../outside')
        self.assertNotEqual(result.returncode, 0)

    def test_instance_load_accepts_valid_config(self) -> None:
        self.make_config(self.instances / "prod.conf")
        result = self.run_shell(["instance_load"], 'instance_load prod; [[ "$INST_VERSION" == 8.3.25.1000 ]]')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_instance_load_rejects_parent_traversal(self) -> None:
        self.make_config(self.root / "outside.conf")
        result = self.run_shell(["instance_load"], 'instance_load ../outside')
        self.assertNotEqual(result.returncode, 0)

    def test_instance_load_does_not_execute_config(self) -> None:
        self.make_config(self.instances / "prod.conf")
        path = self.instances / "prod.conf"
        path.write_text(path.read_text().replace("8.3.25.1000", f"$(touch {self.marker})"))
        result = self.run_shell(["instance_load"], 'instance_load prod')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.marker.exists())

    def test_rename_aborts_on_stop_failure(self) -> None:
        result = self.run_shell(["do_repo_rename"], "do_repo_rename", data="renamed\n", extra={"STOP_RC": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.repo / "marker.txt").read_text(), "original")
        self.assertFalse((self.repos / "renamed").exists())

    def test_rename_succeeds_after_stop(self) -> None:
        result = self.run_shell(["do_repo_rename"], "do_repo_rename", data="renamed\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.repos / "renamed/marker.txt").read_text(), "original")
        self.assertIn("start crserver@prod.service", (self.root / "calls.log").read_text())

    def test_delete_aborts_on_stop_failure(self) -> None:
        result = self.run_shell(["do_repo_delete"], "do_repo_delete", data="repo\n", extra={"STOP_RC": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.repo / "marker.txt").read_text(), "original")

    def test_delete_succeeds_after_stop(self) -> None:
        result = self.run_shell(["do_repo_delete"], "do_repo_delete", data="repo\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.repo.exists())

    def test_repo_backup_aborts_on_stop_failure_and_clears_traps(self) -> None:
        code = 'if do_repo_backup; then rc=0; else rc=$?; fi; [[ -z "$(trap -p INT TERM)" ]] || exit 77; exit "$rc"'
        result = self.run_shell(["do_repo_backup"], code, data="y\n", extra={"STOP_RC": "1"})
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(list(self.backups.glob("*.tar.gz")), [])

    def test_repo_backup_succeeds_and_handles_leading_hyphen(self) -> None:
        shutil.copytree(self.repo, self.repos / "-repo")
        result = self.run_shell(["do_repo_backup"], "do_repo_backup", data="n\n", extra={"SELECTED_REPO": "-repo"})
        self.assertEqual(result.returncode, 0, result.stderr)
        archives = list(self.backups.glob("*.tar.gz"))
        self.assertEqual(len(archives), 1)
        self.assert_archive_data(archives[0], "-repo/marker.txt")

    def make_restore_archive(self, *, single: bool) -> Path:
        filename = "prod_repo_repo_20260101_000000.tar.gz" if single else "prod_20260101_000000.tar.gz"
        path = self.backups / filename
        prefix = "repo" if single else "repositories/repo"
        with tarfile.open(path, "w:gz") as archive:
            directory = tarfile.TarInfo(prefix + "/")
            directory.type = tarfile.DIRTYPE
            directory.mode = 0o750
            archive.addfile(directory)
            payload = b"restored"
            entry = tarfile.TarInfo(prefix + "/marker.txt")
            entry.size = len(payload)
            entry.mode = 0o640
            archive.addfile(entry, io.BytesIO(payload))
        return path

    def test_full_restore_aborts_on_stop_failure(self) -> None:
        self.make_restore_archive(single=False)
        result = self.run_shell(["do_restore"], "do_restore", data="1\ny\n", extra={"STOP_RC": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.repo / "marker.txt").read_text(), "original")

    def test_repo_restore_aborts_on_stop_failure(self) -> None:
        self.make_restore_archive(single=True)
        result = self.run_shell(["do_repo_restore"], "do_repo_restore", data="1\n1\nrepo\n", extra={"STOP_RC": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.repo / "marker.txt").read_text(), "original")
        self.assertEqual(list(self.repos.glob("repo.pre-restore.*")), [])

    def test_repo_restore_succeeds_after_stop(self) -> None:
        self.make_restore_archive(single=True)
        result = self.run_shell(["do_repo_restore"], "do_repo_restore", data="1\n1\nrepo\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.repo / "marker.txt").read_text(), "restored")
        rollback = list(self.repos.glob(".repo.pre-restore.*"))
        self.assertEqual(len(rollback), 1)
        self.assertEqual((rollback[0] / "repo/marker.txt").read_text(), "original")

    def test_full_restore_does_not_offer_single_repo_archive(self) -> None:
        path = self.make_restore_archive(single=True)
        result = self.run_shell(["do_restore"], "do_restore", data="0\n")
        self.assertNotIn(path.name, result.stdout)

    def test_full_restore_still_offers_full_archive(self) -> None:
        path = self.make_restore_archive(single=False)
        result = self.run_shell(["do_restore"], "do_restore", data="0\n")
        self.assertIn(path.name, result.stdout)

    def test_full_backup_rejects_source_disappearing_before_tar(self) -> None:
        code = r'''tar() {
    if [[ "$1" == -czf ]]; then command rm -rf -- "$INST_REPO_DIR"; fi
    command tar "$@"
}
if do_backup; then exit 0; else exit $?; fi'''
        result = self.run_shell(["do_backup"], code)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list(self.backups.glob("*.tar.gz")), [])

    def test_full_backup_roundtrip(self) -> None:
        result = self.run_shell(["do_backup"], "do_backup")
        self.assertEqual(result.returncode, 0, result.stderr)
        archives = list(self.backups.glob("*.tar.gz"))
        self.assertEqual(len(archives), 1)
        self.assert_archive_data(archives[0], "repositories/repo/marker.txt")

    def render_cron(self) -> Path:
        text = function("do_setup_cron_backup")
        template = text.split('cat > "$cron_script" << EOFCRON\n', 1)[1].split("\nEOFCRON", 1)[0]
        code = "keep_days=30; keep_last=0\ncat << EOFCRON\n" + template + "\nEOFCRON\n"
        result = self.run_shell([], code)
        self.assertEqual(result.returncode, 0, result.stderr)
        path = self.root / "generated-cron.sh"
        path.write_text(result.stdout)
        subprocess.run(["bash", "-n", str(path)], check=True)
        return path

    def test_cron_missing_source_does_not_rotate_away_previous_backup(self) -> None:
        old = self.backups / "prod_20200101_000000.tar.gz"
        old.write_bytes(b"previous backup")
        timestamp = time.time() - 40 * 86400
        os.utime(old, (timestamp, timestamp))
        shutil.rmtree(self.repos)
        path = self.render_cron()
        result = subprocess.run(["bash", str(path)], env=self.env, cwd=self.root, capture_output=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(old.exists(), "Failed backup must not rotate away the old backup")
        self.assertEqual(list(self.backups.glob("*.tar.gz")), [old])

    def test_cron_roundtrip(self) -> None:
        path = self.render_cron()
        result = subprocess.run(["bash", str(path)], env=self.env, cwd=self.root, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        archives = list(self.backups.glob("*.tar.gz"))
        self.assertEqual(len(archives), 1)
        self.assert_archive_data(archives[0], "repositories/repo/marker.txt")

    def full_restore(self, *, extra: dict[str, str] | None = None,
                     overrides: str = "", confirmation: str = "1\ny\n") -> subprocess.CompletedProcess[str]:
        code = overrides + "\ndo_restore"
        return self.run_shell(["do_restore"], code, data=confirmation, extra=extra)

    def assert_full_original(self) -> None:
        self.assertEqual((self.repo / "marker.txt").read_text(), "original")
        self.assertFalse((self.root / "unexpected.txt").exists())

    def build_malicious_archive(self, member: tarfile.TarInfo, *, single: bool = False) -> Path:
        path = self.backups / ("prod_repo_repo_20260101_000000.tar.gz" if single
                               else "prod_20260101_000000.tar.gz")
        prefix = "repo" if single else "repositories"
        with tarfile.open(path, "w:gz") as archive:
            root = tarfile.TarInfo(prefix + "/")
            root.type = tarfile.DIRTYPE
            archive.addfile(root)
            if member.isfile():
                content = b"attack"
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
            else:
                archive.addfile(member)
        return path

    def test_full_restore_staged_replace_and_rollback_copy(self) -> None:
        self.make_restore_archive(single=False)
        (self.repos / "stale.txt").write_text("old data")
        result = self.full_restore()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.repo / "marker.txt").read_text(), "restored")
        self.assertFalse((self.repos / "stale.txt").exists(), "Restore must replace, not merge")
        candidates = list(self.root.glob(".repositories.pre-restore.*/repositories"))
        self.assertEqual(len(candidates), 1)
        self.assertEqual((candidates[0] / "repo/marker.txt").read_text(), "original")
        self.assertEqual((candidates[0] / "stale.txt").read_text(), "old data")
        self.assertIn("stop crserver@prod.service", (self.root / "calls.log").read_text())
        self.assertIn("start crserver@prod.service", (self.root / "calls.log").read_text())
        self.assertEqual(list(self.root.glob(".crserver-restore.*")), [])

    def test_full_restore_stopped_service_remains_stopped(self) -> None:
        self.make_restore_archive(single=False)
        result = self.full_restore(extra={"ACTIVE_RC": "3", "STOP_RC": "1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.repo / "marker.txt").read_text(), "restored")
        calls = (self.root / "calls.log").read_text()
        self.assertNotIn("stop crserver@prod.service", calls)
        self.assertNotIn("start crserver@prod.service", calls)

    def test_full_restore_rejects_wrong_root_without_stopping_service(self) -> None:
        info = tarfile.TarInfo("something-else/marker.txt")
        self.build_malicious_archive(info)
        result = self.full_restore()
        self.assertNotEqual(result.returncode, 0)
        self.assert_full_original()
        self.assertFalse((self.root / "calls.log").exists())

    def test_full_restore_rejects_traversal_without_stopping_service(self) -> None:
        member = tarfile.TarInfo("repositories/../../unexpected.txt")
        self.build_malicious_archive(member)
        result = self.full_restore()
        self.assertNotEqual(result.returncode, 0)
        self.assert_full_original()
        self.assertFalse((self.root / "calls.log").exists())

    def test_full_restore_rejects_symlink_without_stopping_service(self) -> None:
        member = tarfile.TarInfo("repositories/link")
        member.type = tarfile.SYMTYPE
        member.linkname = "../../outside"
        self.build_malicious_archive(member)
        result = self.full_restore()
        self.assertNotEqual(result.returncode, 0)
        self.assert_full_original()
        self.assertFalse((self.root / "calls.log").exists())

    def test_full_restore_rejects_hardlinks_and_special_files(self) -> None:
        for kind in (tarfile.LNKTYPE, tarfile.FIFOTYPE, tarfile.CHRTYPE):
            with self.subTest(kind=kind):
                member = tarfile.TarInfo("repositories/unsafe")
                member.type = kind
                member.linkname = "../../outside"
                self.build_malicious_archive(member)
                result = self.full_restore()
                self.assertNotEqual(result.returncode, 0)
                self.assert_full_original()
                self.assertFalse((self.root / "calls.log").exists())

    def test_full_restore_rejects_duplicate_entries(self) -> None:
        path = self.make_restore_archive(single=False)
        with tarfile.open(path, "w:gz") as archive:
            for i in range(2):
                root = tarfile.TarInfo("repositories/")
                root.type = tarfile.DIRTYPE
                archive.addfile(root)
        result = self.full_restore()
        self.assertNotEqual(result.returncode, 0)
        self.assert_full_original()

    def test_full_restore_unpack_failure_does_not_stop_or_change_working_data(self) -> None:
        self.make_restore_archive(single=False)
        result = self.full_restore(overrides='''tar() {
    if [[ "$1" == -xzf ]]; then return 42; fi
    command tar "$@"
}''')
        self.assertNotEqual(result.returncode, 0)
        self.assert_full_original()
        self.assertFalse((self.root / "calls.log").exists())
        self.assertEqual(list(self.root.glob(".crserver-restore.*")), [])

    def test_full_restore_move_failure_rolls_back(self) -> None:
        self.make_restore_archive(single=False)
        result = self.full_restore(overrides='''mv() {
    if [[ "${4:-}" == "$INST_REPO_DIR" && "${3:-}" == */.crserver-restore.*/repositories ]]; then
        return 42
    fi
    command mv "$@"
}''')
        self.assertNotEqual(result.returncode, 0)
        self.assert_full_original()
        self.assertEqual(list(self.root.glob(".repositories.pre-restore.*")), [])
        self.assertIn("start crserver@prod.service", (self.root / "calls.log").read_text())

    def test_full_restore_start_failure_rolls_back(self) -> None:
        self.make_restore_archive(single=False)
        result = self.full_restore(extra={"START_RC": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assert_full_original()
        self.assertEqual(list(self.root.glob(".repositories.pre-restore.*")), [])

    def test_full_restore_aborts_before_modification_on_stop_failure(self) -> None:
        self.make_restore_archive(single=False)
        result = self.full_restore(extra={"STOP_RC": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assert_full_original()
        self.assertEqual(list(self.root.glob(".crserver-restore.*")), [])
        self.assertEqual(list(self.root.glob(".repositories.pre-restore.*")), [])

    def test_full_restore_refuses_root_as_target(self) -> None:
        result = self.run_shell(["restore_full_archive"],
                                'INST_REPO_DIR="/"; restore_full_archive "$TEST_ROOT/nonexistent"')
        self.assertNotEqual(result.returncode, 0)
        self.assert_full_original()

    def test_full_backup_does_not_overwrite_existing_same_second_archive(self) -> None:
        filename = self.backups / "prod_20260101_000000.tar.gz"
        filename.write_bytes(b"existing-complete-backup")
        result = self.run_shell(["do_backup"], "date() { echo 20260101_000000; }; do_backup")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(filename.read_bytes(), b"existing-complete-backup")
        self.assertEqual(list(self.backups.glob(".*backup.*")), [])

    def test_full_backup_respects_instance_lock(self) -> None:
        lockdir = Path(self.env["CRSERVER_LOCK_DIR"])
        lockdir.mkdir()
        with open(lockdir / "prod.lock", "w") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.run_shell(["do_backup"], "do_backup")
            self.assertEqual(result.returncode, 75, result.stderr)
        self.assertEqual(list(self.backups.glob("*.tar.gz")), [])

    def test_cron_backup_respects_instance_lock(self) -> None:
        path = self.render_cron()
        lockdir = Path(self.env["CRSERVER_LOCK_DIR"])
        lockdir.mkdir()
        with open(lockdir / "prod.lock", "w") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = subprocess.run(["bash", str(path)], env=self.env, cwd=self.root,
                                    capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertEqual(list(self.backups.glob("*.tar.gz")), [])

    def test_repo_restore_rejects_symlink_archive(self) -> None:
        member = tarfile.TarInfo("repo/unsafe")
        member.type = tarfile.SYMTYPE
        member.linkname = "../../outside"
        self.build_malicious_archive(member, single=True)
        result = self.run_shell(["do_repo_restore"], "do_repo_restore", data="1\n")
        self.assertNotEqual(result.returncode, 0)
        self.assert_full_original()
        self.assertFalse((self.root / "calls.log").exists())

    def test_cron_backup_removes_temporary_file_on_source_failure(self) -> None:
        path = self.render_cron()
        shutil.rmtree(self.repos)
        result = subprocess.run(["bash", str(path)], env=self.env, cwd=self.root,
                                capture_output=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list(self.backups.glob(".*backup.*")), [])

    def test_repo_backup_tar_failure_restarts_service_and_removes_partial(self) -> None:
        code = '''tar() {
    if [[ "$1" == -czf ]]; then return 42; fi
    command tar "$@"
}
do_repo_backup'''
        result = self.run_shell(["do_repo_backup"], code, data="y\n")
        self.assertNotEqual(result.returncode, 0)
        self.assert_full_original()
        self.assertEqual(list(self.backups.glob("*.tar.gz")), [])
        self.assertEqual(list(self.backups.glob(".*backup.*")), [])
        self.assertIn("start crserver@prod.service", (self.root / "calls.log").read_text())

    def test_repo_backup_term_restores_running_service(self) -> None:
        code = '''tar() {
    if [[ "$1" == -czf ]]; then kill -TERM "$BASHPID"; return 42; fi
    command tar "$@"
}
do_repo_backup'''
        result = self.run_shell(["do_repo_backup"], code, data="y\n")
        self.assertNotEqual(result.returncode, 0)
        self.assert_full_original()
        self.assertEqual(list(self.backups.glob("*.tar.gz")), [])
        self.assertEqual(list(self.backups.glob(".*backup.*")), [])
        self.assertIn("start crserver@prod.service", (self.root / "calls.log").read_text())

    def test_repo_backup_does_not_overwrite_existing_archive(self) -> None:
        original = self.backups / "prod_repo_repo_20260101_000000.tar.gz"
        original.write_bytes(b"valid-previous")
        result = self.run_shell(["do_repo_backup"],
                                'date() { echo 20260101_000000; }; do_repo_backup', data="n\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(original.read_bytes(), b"valid-previous")
        self.assertEqual(list(self.backups.glob(".*backup.*")), [])

    def test_repo_delete_respects_instance_lock(self) -> None:
        lockdir = Path(self.env["CRSERVER_LOCK_DIR"])
        lockdir.mkdir()
        with open(lockdir / "prod.lock", "w") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.run_shell(["do_repo_delete"], "do_repo_delete", data="repo\n")
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assert_full_original()

    def test_repo_restore_respects_instance_lock(self) -> None:
        self.make_restore_archive(single=True)
        lockdir = Path(self.env["CRSERVER_LOCK_DIR"])
        lockdir.mkdir()
        with open(lockdir / "prod.lock", "w") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.run_shell(["do_repo_restore"], "do_repo_restore", data="1\n1\nrepo\n")
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assert_full_original()

    def test_full_restore_respects_instance_lock(self) -> None:
        self.make_restore_archive(single=False)
        lockdir = Path(self.env["CRSERVER_LOCK_DIR"])
        lockdir.mkdir()
        with open(lockdir / "prod.lock", "w") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.full_restore()
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assert_full_original()

    def test_full_backup_creates_private_file(self) -> None:
        result = self.run_shell(["do_backup"], "do_backup")
        self.assertEqual(result.returncode, 0, result.stderr)
        backup, = list(self.backups.glob("*.tar.gz"))
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)

    def test_full_backup_restore_roundtrip_from_gnu_tar(self) -> None:
        backup = self.run_shell(["do_backup"], "do_backup")
        self.assertEqual(backup.returncode, 0, backup.stderr)
        (self.repo / "marker.txt").write_text("modified")
        (self.repos / "stale.txt").write_text("stale")
        restored = self.full_restore()
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assert_full_original()
        self.assertFalse((self.repos / "stale.txt").exists())

    def test_repo_backup_restore_roundtrip_from_gnu_tar(self) -> None:
        backup = self.run_shell(["do_repo_backup"], "do_repo_backup", data="n\n")
        self.assertEqual(backup.returncode, 0, backup.stderr)
        (self.repo / "marker.txt").write_text("modified")
        restored = self.run_shell(["do_repo_restore"], "do_repo_restore",
                                  data="1\n1\nrepo\n")
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assert_full_original()

    def test_full_restore_rejects_absolute_archive_path(self) -> None:
        member = tarfile.TarInfo("/repositories/marker.txt")
        self.build_malicious_archive(member)
        result = self.full_restore()
        self.assertNotEqual(result.returncode, 0)
        self.assert_full_original()
        self.assertFalse((self.root / "calls.log").exists())

    def test_full_restore_refuses_critical_system_directory(self) -> None:
        result = self.run_shell(["restore_full_archive"],
                                'INST_REPO_DIR="/etc"; restore_full_archive "$TEST_ROOT/nonexistent"')
        self.assertNotEqual(result.returncode, 0)
        self.assert_full_original()

    def probe(self, host: str, port: str) -> subprocess.CompletedProcess[str]:
        body = function("do_tools_menu")
        match = re.search(r'^\s*if (timeout 3 bash -c .*?) 2>/dev/null; then$', body, re.MULTILINE)
        self.assertIsNotNone(match)
        code = f"test_ip={shlex.quote(host)}\nINST_PORT={shlex.quote(port)}\n" + match[1]
        return self.run_shell([], code)

    def _record_calls(self) -> str:
        log = self.root / "calls.log"
        return log.read_text() if log.exists() else ""

    def test_full_backup_cold_mode_stops_then_restarts(self) -> None:
        code = r'''
        tar() {
            if [[ "$1" == -czf ]]; then
                [[ -f "$TEST_ROOT/stop-marker" ]] || return 42
            fi
            command tar "$@"
        }
        systemctl() {
            printf '%s\\n' "$*" >> "$CALL_LOG"
            case "$1" in
                is-active) return 0 ;;
                stop) : > "$TEST_ROOT/stop-marker" ;;
                start) rm -f "$TEST_ROOT/stop-marker" ;;
                *) return 99 ;;
            esac
        }
        do_backup
        '''
        result = self.run_shell(["do_backup"], code)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_archive_data(next(self.backups.glob("*.tar.gz")), "repositories/repo/marker.txt")
        self.assertFalse((self.root / "stop-marker").exists())
        calls = self._record_calls()
        self.assertLess(calls.index("stop crserver@prod"), calls.index("start crserver@prod"))

    def test_full_backup_stop_failure_aborts_and_attempts_restart(self) -> None:
        result = self.run_shell(["do_backup"], "do_backup", extra={"STOP_RC": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list(self.backups.glob("*.tar.gz")), [])
        self.assertIn("stop crserver@prod.service", self._record_calls())
        self.assertIn("start crserver@prod.service", self._record_calls())

    def test_full_backup_start_failure_does_not_publish(self) -> None:
        result = self.run_shell(["do_backup"], "do_backup", extra={"START_RC": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list(self.backups.glob("*.tar.gz")), [])
        self.assertEqual(len(list(self.backups.glob(".*_backup.*"))), 0)

    def test_full_backup_failure_after_stop_attempts_restart(self) -> None:
        code = r'''
        tar() { if [[ "$1" == -czf ]]; then return 42; fi; command tar "$@"; }
        do_backup
        '''
        result = self.run_shell(["do_backup"], code)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stop crserver@prod.service", self._record_calls())
        self.assertIn("start crserver@prod.service", self._record_calls())
        self.assertEqual(list(self.backups.glob("*.tar.gz")), [])

    def test_full_backup_does_not_overwrite_on_racy_publication(self) -> None:
        code = r'''
        ln() {
            printf 'precious-old-archive' > "$3"
            command ln "$@"
        }
        do_backup
        '''
        result = self.run_shell(["do_backup"], code)
        self.assertNotEqual(result.returncode, 0)
        files = list(self.backups.glob("*.tar.gz"))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_bytes(), b"precious-old-archive")

    def test_repo_backup_cold_mode_cannot_skip_stop_with_n(self) -> None:
        result = self.run_shell(["do_repo_backup"], "do_repo_backup", data="n\\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("stop crserver@prod.service", self._record_calls())
        self.assertIn("start crserver@prod.service", self._record_calls())

    def test_repo_backup_cli_uses_same_consistent_path(self) -> None:
        result = self.run_shell(["_do_repo_backup_locked"], 'with_instance_lock _do_repo_backup_locked repo')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("stop crserver@prod.service", self._record_calls())
        self.assert_archive_data(next(self.backups.glob("*.tar.gz")), "repo/marker.txt")

    def test_cron_backup_cold_mode_stop_then_start(self) -> None:
        cron = self.render_cron()
        result = subprocess.run(["bash", str(cron)], env=self.env, cwd=self.root, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self._record_calls()
        self.assertLess(calls.index("stop crserver@prod"), calls.index("start crserver@prod"))
        self.assert_archive_data(next(self.backups.glob("*.tar.gz")), "repositories/repo/marker.txt")

    def test_cron_stop_failure_does_not_publish_or_rotate(self) -> None:
        old = self.backups / "prod_20200101_000000.tar.gz"
        old.write_bytes(b"valid older backup")
        os.utime(old, (time.time() - 50 * 86400, time.time() - 50 * 86400))
        cron = self.render_cron()
        result = subprocess.run(["bash", str(cron)], env=self.env | {"STOP_RC": "1"},
                                cwd=self.root, capture_output=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(old.exists())
        self.assertEqual(list(self.backups.glob("*.tar.gz")), [old])
        self.assertIn("start crserver@prod.service", self._record_calls())

    def test_cron_tar_failure_restarts_service_and_preserves_old_copy(self) -> None:
        old = self.backups / "prod_20200101_000000.tar.gz"
        old.write_bytes(b"previous")
        os.utime(old, (time.time() - 40 * 86400, time.time() - 40 * 86400))
        cron = self.render_cron()
        fake_tar = self.root / "bin" / "tar"
        fake_tar.write_text('#!/bin/sh\\nexit 42\\n')
        fake_tar.chmod(0o755)
        result = subprocess.run(["bash", str(cron)], env=self.env, cwd=self.root, capture_output=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("start crserver@prod.service", self._record_calls())
        self.assertEqual(list(self.backups.glob("*.tar.gz")), [old])

    def test_cron_start_failure_preserves_old_copy(self) -> None:
        old = self.backups / "prod_20200101_000000.tar.gz"
        old.write_bytes(b"previous")
        os.utime(old, (time.time() - 40 * 86400, time.time() - 40 * 86400))
        cron = self.render_cron()
        result = subprocess.run(["bash", str(cron)], env=self.env | {"START_RC": "1"},
                                cwd=self.root, capture_output=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list(self.backups.glob("*.tar.gz")), [old])

    def _simulate_interrupted_full_restore(self, suffix: str = "aaaaaa") -> Path:
        saved = self.root / f".repositories.pre-restore.{suffix}"
        saved.mkdir()
        shutil.move(str(self.repos), saved / "repositories")
        return saved

    def test_recovery_status_reports_missing_target_and_saved_tree(self) -> None:
        saved = self._simulate_interrupted_full_restore()
        result = self.run_shell(["recovery_status", "recovery_scan"], "recovery_status")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(str(saved / "repositories"), result.stdout)
        self.assertIn("ВНИМАНИЕ", result.stdout)

    def test_recovery_restore_missing_reinstates_data_without_start(self) -> None:
        saved = self._simulate_interrupted_full_restore()
        result = self.run_shell(["recovery_restore_missing", "recovery_scan"],
                                "with_instance_lock recovery_restore_missing", extra={"ACTIVE_RC": "3"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.repo / "marker.txt").read_text(), "original")
        self.assertFalse(saved.exists())
        self.assertNotIn("start", self._record_calls())

    def test_recovery_restore_missing_refuses_running_service(self) -> None:
        saved = self._simulate_interrupted_full_restore()
        result = self.run_shell(["recovery_restore_missing", "recovery_scan"],
                                "with_instance_lock recovery_restore_missing", extra={"ACTIVE_RC": "0"})
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.repos.exists())
        self.assertTrue((saved / "repositories").is_dir())

    def test_recovery_restore_missing_refuses_existing_target(self) -> None:
        saved = self.root / ".repositories.pre-restore.aaaaaa"
        (saved / "repositories").mkdir(parents=True)
        (saved / "repositories" / "marker.txt").write_text("old")
        result = self.run_shell(["recovery_restore_missing", "recovery_scan"],
                                "with_instance_lock recovery_restore_missing", extra={"ACTIVE_RC": "3"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.repo / "marker.txt").read_text(), "original")
        self.assertEqual((saved / "repositories/marker.txt").read_text(), "old")

    def test_recovery_restore_missing_refuses_ambiguous_candidates(self) -> None:
        saved = self._simulate_interrupted_full_restore()
        other = self.root / ".repositories.pre-restore.bbbbbb"
        shutil.copytree(saved / "repositories", other / "repositories")
        result = self.run_shell(["recovery_restore_missing", "recovery_scan"],
                                "with_instance_lock recovery_restore_missing", extra={"ACTIVE_RC": "3"})
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.repos.exists())
        self.assertEqual(len(list(self.root.glob(".repositories.pre-restore.*"))), 2)

    def test_recovery_restore_missing_refuses_symlink_candidate(self) -> None:
        saved = self._simulate_interrupted_full_restore()
        outside = self.root / "elsewhere"
        outside.mkdir()
        shutil.rmtree(saved / "repositories")
        (saved / "repositories").symlink_to(outside, target_is_directory=True)
        result = self.run_shell(["recovery_restore_missing", "recovery_scan"],
                                "with_instance_lock recovery_restore_missing", extra={"ACTIVE_RC": "3"})
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.repos.exists())
        self.assertTrue(outside.is_dir())

    def _cli_repo(self, cmd: str, *, data: str = "", extra: dict[str, str] | None = None):
        setup = r'''
        cli_select_instance() { SELECTED_INSTANCE=prod; }
        instance_load() { INST_NAME=prod; INST_REPO_DIR="$TEST_ROOT/repositories"; INST_PORT=1542; }
        '''
        return self.run_shell(["cli_run_on_instance", "validate_repo_name", "_do_repo_rename_locked",
                               "_do_repo_delete_locked", "_do_repo_backup_locked", "restore_repository_archive"],
                              setup + "\ncli_run_on_instance repo " + cmd, data=data, extra=extra)

    def test_cli_repo_delete_requires_explicit_force(self) -> None:
        result = self._cli_repo("delete repo")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.repo.is_dir())
        self.assertNotIn("stop", self._record_calls())

    def test_cli_repo_delete_with_force_checks_stop(self) -> None:
        result = self._cli_repo("delete repo --force", extra={"STOP_RC": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.repo.is_dir())
        self.assertIn("stop crserver@prod.service", self._record_calls())

    def test_cli_repo_delete_with_force_succeeds(self) -> None:
        result = self._cli_repo("delete repo --force")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.repo.exists())

    def test_cli_repo_rename_checks_stop_failure(self) -> None:
        result = self._cli_repo("rename repo other", extra={"STOP_RC": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.repo.is_dir())
        self.assertFalse((self.repos / "other").exists())

    def test_cli_repo_rename_succeeds_with_lock(self) -> None:
        result = self._cli_repo("rename repo other")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.repos / "other/marker.txt").read_text(), "original")

    def test_cli_repo_backup_uses_cold_path(self) -> None:
        result = self._cli_repo("backup repo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("stop crserver@prod.service", self._record_calls())
        self.assert_archive_data(next(self.backups.glob("*.tar.gz")), "repo/marker.txt")

    def test_cli_repo_restore_refuses_unsafe_symlink_before_stop(self) -> None:
        self.build_malicious_archive(tarfile.TarInfo("repo/pointer"), single=True)
        path = self.backups / "prod_repo_repo_20260101_000000.tar.gz"
        with tarfile.open(path, "w:gz") as archive:
            info = tarfile.TarInfo("repo/")
            info.type = tarfile.DIRTYPE
            archive.addfile(info)
            link = tarfile.TarInfo("repo/pointer")
            link.type = tarfile.SYMTYPE
            link.linkname = "../../outside"
            archive.addfile(link)
        result = self._cli_repo("restore " + shlex.quote(str(path)) + " --force")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.repo / "marker.txt").read_text(), "original")
        self.assertNotIn("stop", self._record_calls())

    def test_cli_repo_restore_requires_force_to_replace(self) -> None:
        path = self.make_restore_archive(single=True)
        result = self._cli_repo("restore " + shlex.quote(str(path)))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.repo / "marker.txt").read_text(), "original")

    def test_cli_repo_restore_safe_replace_preserves_rollback(self) -> None:
        path = self.make_restore_archive(single=True)
        result = self._cli_repo("restore " + shlex.quote(str(path)) + " --force")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.repo / "marker.txt").read_text(), "restored")
        old = list(self.repos.glob(".repo.pre-restore.*/repo/marker.txt"))
        self.assertEqual(len(old), 1)
        self.assertEqual(old[0].read_text(), "original")

    def test_cli_repo_restore_failure_to_restart_rolls_back(self) -> None:
        path = self.make_restore_archive(single=True)
        result = self._cli_repo("restore " + shlex.quote(str(path)) + " --force", extra={"START_RC": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.repo / "marker.txt").read_text(), "original")

    def test_cli_repo_restore_new_name_does_not_touch_original(self) -> None:
        path = self.make_restore_archive(single=True)
        result = self._cli_repo("restore " + shlex.quote(str(path)) + " --as restored")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.repo / "marker.txt").read_text(), "original")
        self.assertEqual((self.repos / "restored/marker.txt").read_text(), "restored")

    def _simulate_interrupted_repo_restore(self, suffix: str = "aaaaaa") -> Path:
        saved = self.repos / f".repo.pre-restore.{suffix}"
        saved.mkdir()
        shutil.move(str(self.repo), saved / "repo")
        return saved

    def test_repo_recovery_reports_crashed_restore(self) -> None:
        saved = self._simulate_interrupted_repo_restore()
        result = self.run_shell(["recovery_repo_scan", "recovery_repo_status"],
                                "recovery_repo_status repo")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(str(saved / "repo"), result.stdout)

    def test_repo_recovery_restores_single_candidate_without_start(self) -> None:
        saved = self._simulate_interrupted_repo_restore()
        result = self.run_shell(["recovery_repo_scan", "recovery_repo_restore_missing"],
                                "with_instance_lock recovery_repo_restore_missing repo", extra={"ACTIVE_RC": "3"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.repo / "marker.txt").read_text(), "original")
        self.assertFalse(saved.exists())
        self.assertNotIn("start", self._record_calls())

    def test_repo_recovery_rejects_multiple_candidates(self) -> None:
        saved = self._simulate_interrupted_repo_restore()
        other = self.repos / ".repo.pre-restore.bbbbbb"
        shutil.copytree(saved / "repo", other / "repo")
        result = self.run_shell(["recovery_repo_scan", "recovery_repo_restore_missing"],
                                "with_instance_lock recovery_repo_restore_missing repo", extra={"ACTIVE_RC": "3"})
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.repo.exists())
        self.assertTrue((saved / "repo").exists())

    def test_repo_recovery_refuses_to_overwrite_existing_repo(self) -> None:
        saved = self.repos / ".repo.pre-restore.aaaaaa"
        (saved / "repo").mkdir(parents=True)
        (saved / "repo/marker.txt").write_text("old")
        result = self.run_shell(["recovery_repo_scan", "recovery_repo_restore_missing"],
                                "with_instance_lock recovery_repo_restore_missing repo", extra={"ACTIVE_RC": "3"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.repo / "marker.txt").read_text(), "original")

    def test_repo_recovery_refuses_running_service(self) -> None:
        saved = self._simulate_interrupted_repo_restore()
        result = self.run_shell(["recovery_repo_scan", "recovery_repo_restore_missing"],
                                "with_instance_lock recovery_repo_restore_missing repo", extra={"ACTIVE_RC": "0"})
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.repo.exists())
        self.assertTrue((saved / "repo").exists())

    def test_repo_recovery_ignores_symlink_candidate(self) -> None:
        saved = self._simulate_interrupted_repo_restore()
        shutil.rmtree(saved / "repo")
        (saved / "repo").symlink_to(self.root, target_is_directory=True)
        result = self.run_shell(["recovery_repo_scan", "recovery_repo_restore_missing"],
                                "with_instance_lock recovery_repo_restore_missing repo", extra={"ACTIVE_RC": "3"})
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.repo.exists())

    def test_tcp_probe_does_not_execute_host_input(self) -> None:
        self.probe('$(printf injected > "$PROBE_MARKER")', "1")
        self.assertFalse(self.marker.exists(), "Host input was executed as shell code")

    def test_tcp_probe_does_not_execute_port_input(self) -> None:
        self.probe("127.0.0.1", '$(printf injected > "$PROBE_MARKER")')
        self.assertFalse(self.marker.exists(), "Port input was executed as shell code")

    def test_tcp_probe_connects_to_loopback(self) -> None:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            result = self.probe("127.0.0.1", str(listener.getsockname()[1]))
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
