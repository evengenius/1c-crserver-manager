#!/usr/bin/env python3
"""Apply reviewed, version-pinned fixes without running the manager as root.

Default: validate and test a temporary candidate; leave the checkout unchanged.
Use --apply to write the tested candidate, CI job, and regression tests.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable

BASE_COMMIT = "8f2f384460a64cc3ec3cb73a1b7a3a75aaa13ed5"
SCRIPT_BLOB = "5a70cbd45617f543f4a0d5f8b290e1db16b0413e"
CI_BLOB = "a08c9890b1b6df6939ae4d85056b3e95da7f22a0"
TEST_NAME = "test_review_regressions.py"


def git_blob_sha(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def function_span(source: str, name: str) -> re.Match[str]:
    # The reviewed functions use unindented opening/closing braces; nested
    # braces are indented. Fail rather than guess if that convention changes.
    pattern = rf"^{re.escape(name)}\(\) \{{\n.*?^\}}(?=\n|$)"
    matches = list(re.finditer(pattern, source, re.MULTILINE | re.DOTALL))
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one definition of {name}, got {len(matches)}")
    return matches[0]


def replace_once(text: str, old: str, new: str) -> str:
    count = text.count(old)
    if count != 1:
        raise ValueError(f"Expected one occurrence, got {count}: {old!r}")
    return text.replace(old, new, 1)


NEW_ARCHIVE = r'''make_tar_archive() {
    local archive="$1" cdir="$2" target="$3" errlog="${4:-/dev/null}"
    if command -v pv >/dev/null 2>&1 && [[ -t 1 ]]; then
        local total_kb
        total_kb=$(du -sk -- "${cdir}/${target}" 2>"$errlog" | awk '{print $1+0}') || return $?
        [[ "$total_kb" =~ ^[0-9]+$ ]] || return 1
        local total_bytes=$(( total_kb * 1024 ))
        if (( total_bytes > 0 )); then
            # pipefail is enabled at script startup. Preserve the status of
            # the entire pipeline, including pv and gzip, not only tar.
            if tar -cf - -C "$cdir" -- "$target" 2>"$errlog" \
              | pv -s "$total_bytes" 2>>"$errlog" \
              | gzip > "$archive" 2>>"$errlog"; then
                return 0
            else
                return $?
            fi
        fi
    fi
    # Missing/unreadable/changing input must not produce a successful backup.
    tar -czf "$archive" -C "$cdir" -- "$target" 2>"$errlog"
}'''


def fix_ip(body: str) -> str:
    body = replace_once(body, '[[ "$mask" =~ ^[0-9]+$ ]]',
                        '[[ "$mask" =~ ^(0|[1-9][0-9]?)$ ]]')
    return replace_once(body,
        r'^([0-9]+)\.([0-9]+)\.([0-9]+)\.([0-9]+)$',
        r'^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$')


def fix_exists(body: str) -> str:
    return replace_once(body, '    local name="$1"\n',
                        '    local name="$1"\n    instance_name_valid "$name" || return 1\n')


def fix_load(body: str) -> str:
    return replace_once(body, '    local name="$1"\n', '''    local name="$1"
    if ! instance_name_valid "$name"; then
        log_error "Недопустимое имя инстанса: '${name}'"
        return 1
    fi
''')


def fix_stop(body: str, *, clear_backup_trap: bool = False) -> str:
    pattern = r'^( +)systemctl stop "\$unit" 2>/dev/null \|\| true$'
    matches = list(re.finditer(pattern, body, re.MULTILINE))
    if len(matches) != 1:
        raise ValueError("Expected exactly one ignored service-stop failure")
    match = matches[0]
    indent = match[1]
    lines = [f'{indent}if ! systemctl stop "$unit" 2>/dev/null; then']
    if clear_backup_trap:
        lines.append(f'{indent}    trap - INT TERM')
    lines.extend([
        f'{indent}    log_error "Не удалось остановить ${{unit}}; операция отменена"',
        f'{indent}    return 1',
        f'{indent}fi',
    ])
    return body[:match.start()] + "\n".join(lines) + body[match.end():]


def fix_repo_backup(body: str) -> str:
    body = fix_stop(body, clear_backup_trap=True)
    return replace_once(body, '-C "$INST_REPO_DIR" "$name"',
                        '-C "$INST_REPO_DIR" -- "$name"')


def fix_full_backup(body: str) -> str:
    body = replace_once(body, '--ignore-failed-read ', '')
    return replace_once(body,
        '-C "$(dirname "$INST_REPO_DIR")" "$(basename "$INST_REPO_DIR")"',
        '-C "$(dirname "$INST_REPO_DIR")" -- "$(basename "$INST_REPO_DIR")"')


def fix_cron(body: str) -> str:
    body = replace_once(body, '--ignore-failed-read ', '')
    return replace_once(body,
        r'-C "\$(dirname "\$REPO_DIR")" "\$(basename "\$REPO_DIR")"',
        r'-C "\$(dirname "\$REPO_DIR")" -- "\$(basename "\$REPO_DIR")"')


def fix_full_restore(body: str) -> str:
    body = fix_stop(body)
    return replace_once(body, '"$BACKUP_DIR"/${INST_NAME}_*.tar.gz',
                        '"$BACKUP_DIR"/${INST_NAME}_[0-9]*.tar.gz')


def fix_tools(body: str) -> str:
    return replace_once(body,
        'timeout 3 bash -c "echo >/dev/tcp/${test_ip}/${INST_PORT}"',
        '''timeout 3 bash -c 'exec 3<>"/dev/tcp/$1/$2"' bash "$test_ip" "$INST_PORT"''')


FIXES: dict[str, Callable[[str], str]] = {
    "make_tar_archive": lambda _: NEW_ARCHIVE,
    "validate_ip": fix_ip,
    "instance_exists": fix_exists,
    "instance_load": fix_load,
    "do_repo_rename": fix_stop,
    "do_repo_delete": fix_stop,
    "do_repo_backup": fix_repo_backup,
    "do_repo_restore": fix_stop,
    "do_backup": fix_full_backup,
    "do_restore": fix_full_restore,
    "do_setup_cron_backup": fix_cron,
    "do_tools_menu": fix_tools,
}


def transform(source: str) -> str:
    for name, fix in FIXES.items():
        match = function_span(source, name)
        changed = fix(match[0])
        if changed == match[0]:
            raise ValueError(f"No change produced for {name}")
        source = source[:match.start()] + changed + source[match.end():]
    return source


CI_JOB = '''
  regression-tests:
    runs-on: ubuntu-latest
    name: Regression tests (isolated Bash functions)
    steps:
      - uses: actions/checkout@v4
      - name: Run regression tests without root or 1C
        run: python3 -m unittest discover -s tests -p 'test_review_regressions.py' -v
'''


def atomic_write(path: Path, data: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", type=Path, help="Local checkout of 1c-crserver-manager")
    parser.add_argument("--apply", action="store_true", help="Write the candidate after all checks pass")
    parser.add_argument("--diff", type=Path, help="Also save a unified patch (script, CI, tests)")
    args = parser.parse_args()
    root = args.repository.resolve()
    script = root / "crserver-manager.sh"
    ci = root / ".github/workflows/ci.yml"
    tests = root / "tests" / TEST_NAME
    bundled_tests = Path(__file__).resolve().parent / "tests" / TEST_NAME
    for command in ("bash", "tar", "gzip", "timeout"):
        if shutil.which(command) is None:
            raise ValueError(f"Missing required command: {command}")
    old: dict[Path, bytes] = {}
    for path, expected in ((script, SCRIPT_BLOB), (ci, CI_BLOB)):
        if path.is_symlink():
            raise ValueError(f"Refusing to overwrite a symlink: {path}")
        old[path] = path.read_bytes()
        actual = git_blob_sha(old[path])
        if actual != expected:
            raise ValueError(f"{path.name}: version/local changes differ from reviewed {BASE_COMMIT[:7]}; "
                             f"expected blob {expected}, got {actual}. Nothing was changed.")
    if tests.exists() or tests.is_symlink():
        raise ValueError(f"Refusing to overwrite existing test file: {tests}")
    changed = {
        script: transform(old[script].decode("utf-8")).encode("utf-8"),
        ci: old[ci].rstrip(b"\n") + b"\n" + CI_JOB.encode("utf-8"),
        tests: bundled_tests.read_bytes(),
    }
    # Run only isolated tests. Never source/execute the complete manager as root.
    with tempfile.TemporaryDirectory(prefix="crserver-review-check-") as temporary:
        stage = Path(temporary)
        staged_script = stage / "crserver-manager.sh"
        staged_script.write_bytes(changed[script])
        subprocess.run(["bash", "-n", str(staged_script)], check=True)
        env = os.environ.copy()
        env["CRSERVER_SCRIPT"] = str(staged_script)
        subprocess.run([sys.executable, str(bundled_tests), "-v"], env=env, check=True)
    if args.diff:
        patch: list[str] = []
        for path, data in changed.items():
            relative = path.relative_to(root).as_posix()
            previous = old.get(path, b"").decode("utf-8")
            patch.append(f"diff --git a/{relative} b/{relative}\n")
            if path not in old:
                patch.append("new file mode 100644\n")
            patch.extend(difflib.unified_diff(previous.splitlines(True), data.decode("utf-8").splitlines(True),
                                             fromfile=f"a/{relative}" if previous else "/dev/null",
                                             tofile=f"b/{relative}"))
        if args.diff.resolve() in changed or args.diff.resolve() == bundled_tests:
            raise ValueError("--diff must not point at a source/test file")
        args.diff.write_text("".join(patch), encoding="utf-8")
        print(f"Patch saved to {args.diff}")
    if args.apply:
        # Recheck source files immediately before writing (optimistic concurrency).
        for path, data in old.items():
            if path.read_bytes() != data:
                raise ValueError(f"File changed during checks: {path}; aborting")
        if tests.exists() or tests.is_symlink():
            raise ValueError(f"Test file appeared during checks: {tests}; aborting")
        for path, data in changed.items():
            mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
            atomic_write(path, data, mode)
        print("Applied: crserver-manager.sh, CI workflow, regression tests. No commit/push performed.")
    else:
        print("CHECK PASSED. Checkout unchanged. Add --apply to write the tested changes.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(1)
