"""Offline unit tests for scripts/install.sh using isolated stub binaries."""

from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = ROOT / "scripts" / "install.sh"


def _make_executable(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _build_local_zip(dest: Path) -> Path:
    skill_root = ROOT / "skills" / "nwpu-campus"
    with zipfile.ZipFile(dest, "w") as zf:
        for file_path in sorted(skill_root.rglob("*")):
            if file_path.is_file():
                rel = file_path.relative_to(ROOT).as_posix()
                zf.write(file_path, f"nwpu-campus-main/{rel}")
    return dest


def _minimal_posix_bin(tmp_path: Path) -> Path:
    """Expose only standard POSIX utilities so real uv/pipx/nwpu-campus on PATH are hidden."""
    sys_bin = tmp_path / "sysbin"
    sys_bin.mkdir(parents=True, exist_ok=True)
    for tool in ("sh", "uname", "mktemp", "rm", "mkdir", "cp", "mv", "ln", "dirname", "tr", "unzip", "cat", "chmod", "readlink"):
        found = shutil.which(tool)
        if found:
            link = sys_bin / tool
            if not link.exists():
                link.symlink_to(found)
    return sys_bin


def _base_env(tmp_path: Path, stub_bin: Path, sys_bin: Path, *, home: Path, zip_path: Path) -> dict[str, str]:
    return {
        "HOME": str(home),
        "PATH": f"{stub_bin}:{sys_bin}",
        "TMPDIR": str(tmp_path / "tmp"),
        "CI": "true",
        "NWPU_CAMPUS_SOURCE": str(zip_path),
    }


def _run_piped_install(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    Path(env["TMPDIR"]).mkdir(parents=True, exist_ok=True)
    Path(env["HOME"]).mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        ["/bin/sh"],
        input=INSTALL_SH.read_text(encoding="utf-8"),
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX sh installer tests run on macOS/Linux")
def test_install_sh_skips_existing_cli_and_preserves_existing_skill(tmp_path: Path) -> None:
    home = tmp_path / "home"
    stub_bin = tmp_path / "stub_bin"
    sys_bin = _minimal_posix_bin(tmp_path)
    zip_path = _build_local_zip(tmp_path / "nwpu-campus-main.zip")
    calls_log = tmp_path / "calls.log"

    _make_executable(stub_bin / "nwpu-campus", "#!/bin/sh\necho 'nwpu-campus 0.1.0'\n")
    _make_executable(stub_bin / "uv", f"#!/bin/sh\necho \"uv $*\" >> '{calls_log}'\nexit 99\n")

    canon_skill = home / ".agents" / "skills" / "nwpu-campus"
    (canon_skill / "references").mkdir(parents=True)
    (canon_skill / "SKILL.md").write_text("custom", encoding="utf-8")
    (canon_skill / "references" / "output-style.md").write_text("custom-style", encoding="utf-8")
    claude_skill = home / ".claude" / "skills" / "nwpu-campus"
    claude_skill.parent.mkdir(parents=True)
    claude_skill.symlink_to(canon_skill)

    env = _base_env(tmp_path, stub_bin, sys_bin, home=home, zip_path=zip_path)
    env["NWPU_CAMPUS_SKILL"] = "claude-code,codex"
    proc = _run_piped_install(env)

    assert proc.returncode == 0, proc.stderr
    assert "skipping CLI install" in proc.stdout
    assert "Verified CLI: nwpu-campus 0.1.0" in proc.stdout
    assert not calls_log.exists(), "uv must not be called when nwpu-campus is already installed"
    assert (canon_skill / "SKILL.md").read_text(encoding="utf-8") == "custom"


@pytest.mark.skipif(os.name == "nt", reason="POSIX sh installer tests run on macOS/Linux")
def test_install_sh_refuses_to_overwrite_broken_existing_cli(tmp_path: Path) -> None:
    home = tmp_path / "home"
    stub_bin = tmp_path / "stub_bin"
    sys_bin = _minimal_posix_bin(tmp_path)
    zip_path = _build_local_zip(tmp_path / "nwpu-campus-main.zip")

    broken = _make_executable(stub_bin / "nwpu-campus", "#!/bin/sh\necho 'boom' >&2\nexit 1\n")
    original = broken.read_text(encoding="utf-8")

    env = _base_env(tmp_path, stub_bin, sys_bin, home=home, zip_path=zip_path)
    env["NWPU_CAMPUS_SKILL"] = "none"
    proc = _run_piped_install(env)

    assert proc.returncode != 0
    assert "Refusing to overwrite" in proc.stderr
    assert broken.read_text(encoding="utf-8") == original


@pytest.mark.skipif(os.name == "nt", reason="POSIX sh installer tests run on macOS/Linux")
def test_install_sh_reuses_uv_creates_canonical_and_symlinks_idempotently(tmp_path: Path) -> None:
    home = tmp_path / "home"
    stub_bin = tmp_path / "stub_bin"
    tool_bin = tmp_path / "uv_tool_bin"
    sys_bin = _minimal_posix_bin(tmp_path)
    zip_path = _build_local_zip(tmp_path / "nwpu-campus-main.zip")
    calls_log = tmp_path / "uv_calls.log"

    _make_executable(
        stub_bin / "uv",
        f"""#!/bin/sh
if [ "$1" = "--version" ]; then
    echo "uv 0.9.0"
    exit 0
fi
if [ "$1" = "tool" ] && [ "$2" = "dir" ] && [ "$3" = "--bin" ]; then
    echo "{tool_bin}"
    exit 0
fi
if [ "$1" = "tool" ] && [ "$2" = "install" ]; then
    echo "install:$3" >> "{calls_log}"
    mkdir -p "{tool_bin}"
    printf '#!/bin/sh\\necho "nwpu-campus 0.1.0"\\n' > "{tool_bin}/nwpu-campus"
    chmod +x "{tool_bin}/nwpu-campus"
    exit 0
fi
exit 1
""",
    )

    env = _base_env(tmp_path, stub_bin, sys_bin, home=home, zip_path=zip_path)
    env["UV_TOOL_BIN_DIR"] = str(tool_bin)
    env["NWPU_CAMPUS_SKILL"] = "claude-code,cursor"

    first = _run_piped_install(env)
    assert first.returncode == 0, first.stderr
    assert calls_log.read_text(encoding="utf-8").strip() == f"install:{zip_path}"

    canon = home / ".agents" / "skills" / "nwpu-campus"
    claude_link = home / ".claude" / "skills" / "nwpu-campus"
    cursor_link = home / ".cursor" / "skills" / "nwpu-campus"

    assert (canon / "SKILL.md").is_file()
    assert (canon / "references" / "output-style.md").is_file()
    assert claude_link.is_symlink() and claude_link.resolve() == canon.resolve()
    assert cursor_link.is_symlink() and cursor_link.resolve() == canon.resolve()

    # Second run must be completely idempotent: no reinstall, sentinel preserved.
    sentinel = canon / "local-note.txt"
    sentinel.write_text("keep-me", encoding="utf-8")
    second = _run_piped_install(env)
    assert second.returncode == 0, second.stderr
    assert calls_log.read_text(encoding="utf-8").splitlines() == [f"install:{zip_path}"]
    assert sentinel.read_text(encoding="utf-8") == "keep-me"


@pytest.mark.skipif(os.name == "nt", reason="POSIX sh installer tests run on macOS/Linux")
def test_install_sh_reuses_pipx_with_python311_and_installs_codex_canonical(tmp_path: Path) -> None:
    home = tmp_path / "home"
    stub_bin = tmp_path / "stub_bin"
    pipx_bin = tmp_path / "pipx_bin"
    sys_bin = _minimal_posix_bin(tmp_path)
    zip_path = _build_local_zip(tmp_path / "nwpu-campus-main.zip")
    calls_log = tmp_path / "pipx_calls.log"

    (stub_bin).mkdir(parents=True, exist_ok=True)
    (stub_bin / "python3").symlink_to(sys.executable)
    _make_executable(
        stub_bin / "pipx",
        f"""#!/bin/sh
if [ "$1" = "--version" ]; then
    echo "1.7.1"
    exit 0
fi
if [ "$1" = "install" ]; then
    echo "$*" >> "{calls_log}"
    mkdir -p "{pipx_bin}"
    printf '#!/bin/sh\\necho "nwpu-campus 0.1.0"\\n' > "{pipx_bin}/nwpu-campus"
    chmod +x "{pipx_bin}/nwpu-campus"
    exit 0
fi
exit 1
""",
    )

    env = _base_env(tmp_path, stub_bin, sys_bin, home=home, zip_path=zip_path)
    env["PIPX_BIN_DIR"] = str(pipx_bin)
    env["NWPU_CAMPUS_SKILL"] = "codex"
    proc = _run_piped_install(env)

    assert proc.returncode == 0, proc.stderr
    logged = calls_log.read_text(encoding="utf-8").strip()
    assert logged.startswith("install --python ") and logged.endswith(str(zip_path))
    assert (home / ".agents" / "skills" / "nwpu-campus" / "SKILL.md").is_file()
    assert not (home / ".claude").exists()
    assert not (home / ".cursor").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX sh installer tests run on macOS/Linux")
def test_install_sh_cold_start_installs_uv_and_skips_skills_when_noninteractive(tmp_path: Path) -> None:
    home = tmp_path / "home"
    stub_bin = tmp_path / "stub_bin"
    stub_bin.mkdir(parents=True, exist_ok=True)
    sys_bin = _minimal_posix_bin(tmp_path)
    zip_path = _build_local_zip(tmp_path / "nwpu-campus-main.zip")
    tool_bin = tmp_path / "uv_tool_bin"

    uv_installer = _make_executable(
        tmp_path / "fake-uv-install.sh",
        f"""#!/bin/sh
mkdir -p "$HOME/.local/bin"
cat <<'EOF' > "$HOME/.local/bin/uv"
#!/bin/sh
if [ "$1" = "--version" ]; then
    echo "uv 0.9.0"
    exit 0
fi
if [ "$1" = "tool" ] && [ "$2" = "dir" ] && [ "$3" = "--bin" ]; then
    echo "{tool_bin}"
    exit 0
fi
if [ "$1" = "tool" ] && [ "$2" = "install" ]; then
    mkdir -p "{tool_bin}"
    printf '#!/bin/sh\\necho "nwpu-campus 0.1.0"\\n' > "{tool_bin}/nwpu-campus"
    chmod +x "{tool_bin}/nwpu-campus"
    exit 0
fi
exit 1
EOF
chmod +x "$HOME/.local/bin/uv"
""",
    )

    env = _base_env(tmp_path, stub_bin, sys_bin, home=home, zip_path=zip_path)
    env["UV_TOOL_BIN_DIR"] = str(tool_bin)
    env["NWPU_CAMPUS_UV_INSTALLER"] = str(uv_installer)
    proc = _run_piped_install(env)

    assert proc.returncode == 0, proc.stderr
    assert "Verified CLI: nwpu-campus 0.1.0" in proc.stdout
    assert "Non-interactive session" in proc.stdout
    assert not (home / ".agents").exists()
    assert not (home / ".claude").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX sh installer tests run on macOS/Linux")
def test_install_sh_reuses_canonical_skill_when_linking_new_client_and_rejects_invalid_skill(tmp_path: Path) -> None:
    home = tmp_path / "home"
    stub_bin = tmp_path / "stub_bin"
    sys_bin = _minimal_posix_bin(tmp_path)
    zip_path = _build_local_zip(tmp_path / "nwpu-campus-main.zip")

    _make_executable(stub_bin / "nwpu-campus", "#!/bin/sh\necho 'nwpu-campus 0.1.0'\n")

    # Invalid NWPU_CAMPUS_SKILL fails fast with exit code 2.
    bad_env = _base_env(tmp_path, stub_bin, sys_bin, home=home, zip_path=zip_path)
    bad_env["NWPU_CAMPUS_SKILL"] = "unknown-agent"
    bad_proc = _run_piped_install(bad_env)
    assert bad_proc.returncode == 2
    assert "invalid NWPU_CAMPUS_SKILL" in bad_proc.stderr

    # Existing canonical skill is reused when linking a newly chosen client (cursor).
    canon = home / ".agents" / "skills" / "nwpu-campus"
    (canon / "references").mkdir(parents=True)
    (canon / "SKILL.md").write_text("existing-canonical", encoding="utf-8")
    (canon / "references" / "output-style.md").write_text("existing-style", encoding="utf-8")

    ok_env = _base_env(tmp_path, stub_bin, sys_bin, home=home, zip_path=zip_path)
    ok_env["NWPU_CAMPUS_SKILL"] = "cursor"
    ok_proc = _run_piped_install(ok_env)
    assert ok_proc.returncode == 0, ok_proc.stderr
    assert (canon / "SKILL.md").read_text(encoding="utf-8") == "existing-canonical"
    cursor_link = home / ".cursor" / "skills" / "nwpu-campus"
    assert cursor_link.is_symlink() and cursor_link.resolve() == canon.resolve()


@pytest.mark.skipif(os.name == "nt", reason="POSIX sh installer tests run on macOS/Linux")
def test_install_sh_restores_canonical_for_dangling_canonical_symlink_and_rejects_broken_entries(tmp_path: Path) -> None:
    home = tmp_path / "home"
    stub_bin = tmp_path / "stub_bin"
    sys_bin = _minimal_posix_bin(tmp_path)
    zip_path = _build_local_zip(tmp_path / "nwpu-campus-main.zip")
    _make_executable(stub_bin / "nwpu-campus", "#!/bin/sh\necho 'nwpu-campus 0.1.0'\n")

    # 1. README upgrade flow: canonical removed while client symlink still points to canonical.
    canon = home / ".agents" / "skills" / "nwpu-campus"
    claude_link = home / ".claude" / "skills" / "nwpu-campus"
    claude_link.parent.mkdir(parents=True)
    claude_link.symlink_to(canon)

    env = _base_env(tmp_path, stub_bin, sys_bin, home=home, zip_path=zip_path)
    env["NWPU_CAMPUS_SKILL"] = "claude-code"
    proc = _run_piped_install(env)
    assert proc.returncode == 0, proc.stderr
    assert (canon / "SKILL.md").is_file()
    assert (claude_link / "SKILL.md").is_file()

    # 2. Broken symlink pointing elsewhere must fail rather than overwrite.
    cursor_link = home / ".cursor" / "skills" / "nwpu-campus"
    cursor_link.parent.mkdir(parents=True)
    cursor_link.symlink_to(tmp_path / "nonexistent-elsewhere")
    env["NWPU_CAMPUS_SKILL"] = "cursor"
    bad_link_proc = _run_piped_install(env)
    assert bad_link_proc.returncode != 0
    assert "broken symlink" in bad_link_proc.stderr

    # 3. Empty/incomplete canonical directory must fail rather than silently reuse.
    shutil.rmtree(canon)
    canon.mkdir(parents=True)
    env["NWPU_CAMPUS_SKILL"] = "codex"
    empty_canon_proc = _run_piped_install(env)
    assert empty_canon_proc.returncode != 0
    assert "incomplete or broken" in empty_canon_proc.stderr


@pytest.mark.skipif(os.name == "nt", reason="POSIX sh installer tests run on macOS/Linux")
def test_install_sh_refuses_non_executable_cli_and_handles_aliased_skills_dir(tmp_path: Path) -> None:
    home = tmp_path / "home"
    stub_bin = tmp_path / "stub_bin"
    stub_bin.mkdir(parents=True)
    sys_bin = _minimal_posix_bin(tmp_path)
    zip_path = _build_local_zip(tmp_path / "nwpu-campus-main.zip")

    # Non-executable file at ~/.local/bin/nwpu-campus must fail (never fake success with empty CLI_BIN).
    non_exec = home / ".local" / "bin" / "nwpu-campus"
    non_exec.parent.mkdir(parents=True)
    non_exec.write_text("not-executable", encoding="utf-8")
    env = _base_env(tmp_path, stub_bin, sys_bin, home=home, zip_path=zip_path)
    env["NWPU_CAMPUS_SKILL"] = "none"
    fail_proc = _run_piped_install(env)
    assert fail_proc.returncode != 0
    assert "non-executable" in fail_proc.stderr
    non_exec.unlink()

    # Aliased ~/.claude/skills -> ~/.agents/skills must not create recursive canonical/nwpu-campus symlink.
    _make_executable(stub_bin / "nwpu-campus", "#!/bin/sh\necho 'nwpu-campus 0.1.0'\n")
    agents_skills = home / ".agents" / "skills"
    agents_skills.mkdir(parents=True)
    claude_skills = home / ".claude" / "skills"
    claude_skills.parent.mkdir(parents=True)
    claude_skills.symlink_to(agents_skills)

    env["NWPU_CAMPUS_SKILL"] = "claude-code"
    alias_proc = _run_piped_install(env)
    assert alias_proc.returncode == 0, alias_proc.stderr
    canon = agents_skills / "nwpu-campus"
    assert (canon / "SKILL.md").is_file()
    assert not (canon / "nwpu-campus").exists() and not (canon / "nwpu-campus").is_symlink()


@pytest.mark.skipif(os.name == "nt", reason="POSIX sh installer tests run on macOS/Linux")
def test_install_sh_skips_prompt_without_ci_on_pipe_and_handles_pty_menu_and_sigint(tmp_path: Path) -> None:
    import fcntl
    import pty
    import select
    import termios

    def _attach_ctty() -> None:
        # On Linux, setsid() detaches /dev/tty until TIOCSCTTY explicitly binds fd 0 as controlling terminal.
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    home = tmp_path / "home"
    stub_bin = tmp_path / "stub_bin"
    sys_bin = _minimal_posix_bin(tmp_path)
    zip_path = _build_local_zip(tmp_path / "nwpu-campus-main.zip")
    _make_executable(stub_bin / "nwpu-campus", "#!/bin/sh\necho 'nwpu-campus 0.1.0'\n")

    # 1. Unset CI with piped stdout must not hang or touch skill directories.
    env = _base_env(tmp_path, stub_bin, sys_bin, home=home, zip_path=zip_path)
    env.pop("CI")
    pipe_proc = _run_piped_install(env)
    assert pipe_proc.returncode == 0, pipe_proc.stderr
    assert "Non-interactive session" in pipe_proc.stdout
    assert not (home / ".agents").exists()

    # 2. Interactive PTY menu: invalid entry re-prompts, then "1 3" installs canonical + symlinks.
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    master, slave = pty.openpty()
    p = subprocess.Popen(
        ["/bin/sh", str(INSTALL_SH)],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        close_fds=True,
        env=env,
        start_new_session=True,
        preexec_fn=_attach_ctty,
    )
    os.close(slave)
    buf = b""
    sent_bad = False
    sent_good = False
    deadline = time.time() + 10
    while time.time() < deadline:
        r, _, _ = select.select([master], [], [], 0.2)
        if r:
            try:
                chunk = os.read(master, 4096)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            if (not sent_bad) and b"[default: 0]:" in buf:
                os.write(master, b"9\n")
                sent_bad = True
            elif sent_bad and (not sent_good) and b'Invalid selection "9"' in buf:
                os.write(master, b"1 3\n")
                sent_good = True
        if p.poll() is not None:
            break
    os.close(master)
    assert p.wait(timeout=5) == 0, buf.decode("utf-8", "replace")
    assert sent_bad and sent_good
    assert (home / ".claude" / "skills" / "nwpu-campus").is_symlink()
    assert (home / ".cursor" / "skills" / "nwpu-campus").is_symlink()

    # 3. Ctrl-C (SIGINT) at menu must abort promptly with exit code 130.
    master2, slave2 = pty.openpty()
    p2 = subprocess.Popen(
        ["/bin/sh", str(INSTALL_SH)],
        stdin=slave2,
        stdout=slave2,
        stderr=slave2,
        close_fds=True,
        env=env,
        start_new_session=True,
        preexec_fn=_attach_ctty,
    )
    os.close(slave2)
    buf2 = b""
    sent_int = False
    deadline2 = time.time() + 10
    while time.time() < deadline2:
        r, _, _ = select.select([master2], [], [], 0.2)
        if r:
            try:
                chunk = os.read(master2, 4096)
            except OSError:
                break
            if not chunk:
                break
            buf2 += chunk
            if (not sent_int) and b"[default: 0]:" in buf2:
                os.killpg(os.getpgid(p2.pid), signal.SIGINT)
                sent_int = True
        if p2.poll() is not None:
            break
    os.close(master2)
    rc2 = p2.wait(timeout=5)
    assert sent_int and rc2 == 130, f"expected 130 on SIGINT, got rc={rc2}"


@pytest.mark.skipif(os.name == "nt", reason="POSIX sh installer tests run on macOS/Linux")
def test_install_sh_downloads_archive_over_loopback_http(tmp_path: Path) -> None:
    curl_bin = shutil.which("curl")
    if not curl_bin:
        pytest.skip("curl not installed")

    home = tmp_path / "home"
    stub_bin = tmp_path / "stub_bin"
    sys_bin = _minimal_posix_bin(tmp_path)
    (sys_bin / "curl").symlink_to(curl_bin)
    zip_bytes = _build_local_zip(tmp_path / "nwpu-campus-main.zip").read_bytes()
    _make_executable(stub_bin / "nwpu-campus", "#!/bin/sh\necho 'nwpu-campus 0.1.0'\n")

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Length", str(len(zip_bytes)))
            self.end_headers()
            self.wfile.write(zip_bytes)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = _base_env(tmp_path, stub_bin, sys_bin, home=home, zip_path=tmp_path / "unused.zip")
        env["NWPU_CAMPUS_SOURCE"] = f"http://127.0.0.1:{port}/main.zip"
        env["NWPU_CAMPUS_SKILL"] = "claude-code"
        proc = _run_piped_install(env)
    finally:
        server.shutdown()
        server.server_close()

    assert proc.returncode == 0, proc.stderr
    assert "Downloading archive for skill files" in proc.stdout
    assert (home / ".agents" / "skills" / "nwpu-campus" / "SKILL.md").is_file()
    assert (home / ".claude" / "skills" / "nwpu-campus").is_symlink()
