"""Mechanical guards for agent-facing text: docs must match code, and code hygiene rules are linted."""

from __future__ import annotations

import argparse
import ast
import io
import os
import re
import subprocess
import tokenize
import urllib.parse
from pathlib import Path

import pytest

from nwpu_campus import auth as auth_mod
from nwpu_campus import errors
from nwpu_campus.campus import resolve_building_targets
from nwpu_campus.cli import _build_parser

ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = ROOT / "skills" / "nwpu-campus"
SKILL_MD = SKILL_DIR / "SKILL.md"


def _skill_text() -> str:
    if not SKILL_MD.exists():
        pytest.skip("skill not present in this checkout")
    return SKILL_MD.read_text(encoding="utf-8")


def _subparsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def _command_flags() -> dict[tuple[str, ...], set[str]]:
    out: dict[tuple[str, ...], set[str]] = {}

    def walk(p: argparse.ArgumentParser, path: tuple[str, ...]) -> None:
        out[path] = {s for a in p._actions for s in a.option_strings if s.startswith("--")}
        for name, child in _subparsers(p).items():
            walk(child, path + (name,))

    walk(_build_parser(), ())
    return out


def _parse_cli_invocation(cmd: str) -> tuple[tuple[str, ...], set[str]] | None:
    cmd = cmd.split("#", 1)[0].strip()
    if not cmd.startswith("nwpu-campus "):
        return None
    rest = cmd[len("nwpu-campus ") :].strip()
    if not rest or rest in {"--help", "--version"} or rest.startswith("<"):
        return None
    # Strip leading global flags like `--debug` before extracting subcommand words.
    while True:
        m = re.match(r"^--(?:debug|version)\b\s*", rest)
        if not m:
            break
        rest = rest[m.end() :]
    if not rest or rest.startswith("<") or rest.startswith("--"):
        return None
    words = tuple(re.findall(r"(?<![-\w])([a-z][a-z-]*)(?=\s|$)", rest.split("[", 1)[0].split("--", 1)[0]))
    if not words:
        return None
    return words, set(re.findall(r"--[a-z][a-z-]*", cmd))


def _documented_commands(text: str, *, include_inline: bool = False) -> list[tuple[tuple[str, ...], set[str]]]:
    """Each `nwpu-campus <words> [--flags]` invocation in fenced bash blocks (and optionally inline code)."""
    found: list[tuple[tuple[str, ...], set[str]]] = []
    for block in re.findall(r"```bash\n(.*?)```", text, flags=re.S):
        for raw_cmd in re.split(r"\n(?=nwpu-campus )", block.replace("\\\n", " ")):
            parsed = _parse_cli_invocation(raw_cmd)
            if parsed is not None:
                found.append(parsed)
    if include_inline:
        stripped = re.sub(r"```.*?```", "", text, flags=re.S)
        for inline in re.findall(r"`(nwpu-campus [^`]+)`", stripped):
            parsed = _parse_cli_invocation(inline)
            if parsed is not None:
                found.append(parsed)
    return found


def test_skill_commands_and_flags_exist_in_cli() -> None:
    text = _skill_text()
    flags = _command_flags()
    documented = _documented_commands(text)
    assert documented
    leaves = {p for p in flags if not any(q[: len(p)] == p and q != p for q in flags)}
    doc_leaves: set[tuple[str, ...]] = set()
    for words, doc_flags in documented:
        assert words in leaves, f"unknown command in SKILL.md: {words}"
        doc_leaves.add(words)
        missing = doc_flags - flags[words] - {"--help", "--debug"}
        assert not missing, f"SKILL.md documents flags absent from `{' '.join(words)}`: {sorted(missing)}"

    # Reverse coverage: every non-interactive CLI leaf command must appear in SKILL.md fenced examples,
    # while interactive `auth login` stays documented inline (never as an agent-runnable bash command).
    undocumented = leaves - doc_leaves
    assert undocumented == {("auth", "login")}, f"CLI leaf commands missing from SKILL.md: {sorted(undocumented)}"
    assert "`nwpu-campus auth login [--qr]` is interactive" in text


def test_readme_commands_and_flags_exist_in_cli() -> None:
    readme = ROOT / "README.md"
    if not readme.exists():
        pytest.skip("README.md not present")
    flags = _command_flags()
    leaves = {p for p in flags if not any(q[: len(p)] == p and q != p for q in flags)}
    documented = _documented_commands(readme.read_text(encoding="utf-8"), include_inline=True)
    assert documented, "README.md should document nwpu-campus CLI examples"
    for words, doc_flags in documented:
        assert words in leaves, f"unknown command in README.md: {words}"
        missing = doc_flags - flags[words] - {"--help", "--debug"}
        assert not missing, f"README.md documents flags absent from `{' '.join(words)}`: {sorted(missing)}"


def test_architecture_exit_code_table_and_python_examples_match_src() -> None:
    import importlib

    arch = ROOT / "docs" / "architecture.md"
    if not arch.exists():
        pytest.skip("docs/architecture.md not present")
    text = arch.read_text(encoding="utf-8")

    rows = re.findall(r"^\|\s*`(\d+)`\s*\|\s*`([A-Z_]+)`", text, flags=re.M)
    documented = {code: int(rc) for rc, code in rows}
    actual = {
        c.error_code: c.exit_code
        for c in vars(errors).values()
        if isinstance(c, type) and issubclass(c, errors.AppError) and c is not errors.AppError
    }
    assert documented == actual, f"docs/architecture.md exit codes drift from errors.py: {documented} != {actual}"

    py_blocks = re.findall(r"```python\n(.*?)```", text, flags=re.S)
    assert py_blocks, "docs/architecture.md should include runnable Python examples"
    for block in py_blocks:
        tree = ast.parse(block)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("nwpu_campus"):
                mod = importlib.import_module(node.module)
                for alias in node.names:
                    assert hasattr(mod, alias.name), f"docs/architecture.md imports missing {node.module}.{alias.name}"
            elif isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "endpoint_template" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                        assert kw.value.value in errors.ENDPOINT_TEMPLATES, (
                            f"docs/architecture.md uses unknown endpoint_template: {kw.value.value!r}"
                        )


def test_every_flag_mentioned_in_skill_docs_exists() -> None:
    known = set().union(*_command_flags().values())
    assert "--password" not in known and "--passwd" not in known
    for md in sorted(SKILL_DIR.rglob("*.md")) if SKILL_DIR.exists() else []:
        unknown = set(re.findall(r"--[a-z][a-z-]*[a-z]", md.read_text(encoding="utf-8"))) - known - {"--help", "--debug"}
        assert not unknown, f"{md.name} mentions flags the CLI does not have: {sorted(unknown)}"


def test_skill_frontmatter_and_json_field_refs_match_src() -> None:
    text = _skill_text()
    m = re.match(r"^---\n(.*?)\n---\n", text, flags=re.S)
    assert m, "SKILL.md must start with YAML frontmatter"
    name_m = re.search(r"^name:\s*(\S+)\s*$", m.group(1), flags=re.M)
    assert name_m and name_m.group(1) == SKILL_DIR.name

    src_strings: set[str] = set()
    for py_path in sorted((ROOT / "src" / "nwpu_campus").glob("*.py")):
        for node in ast.walk(ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                src_strings.add(node.value)

    for md in sorted(SKILL_DIR.rglob("*.md")):
        tokens = sorted(set(re.findall(r"`([a-z][a-z0-9_]+_[a-z0-9_]+)`", md.read_text(encoding="utf-8"))))
        missing = [t for t in tokens if t not in src_strings]
        assert not missing, f"{md.name} references snake_case keys absent from src string constants: {missing}"


def test_skill_exit_code_table_matches_error_classes() -> None:
    rows = re.findall(r"^\|\s*`(\d+)`\s*\|\s*`([A-Z_]+)`", _skill_text(), flags=re.M)
    documented = {code: int(rc) for rc, code in rows}
    actual = {c.error_code: c.exit_code for c in vars(errors).values() if isinstance(c, type) and issubclass(c, errors.AppError) and c is not errors.AppError}
    assert documented == actual


def test_skill_building_aliases_resolve() -> None:
    line = next(ln for ln in _skill_text().splitlines() if "Building aliases" in ln)
    changan, youyi = line.split("Youyi accepts", 1)
    for campus, part in (("changan", changan), ("youyi", youyi)):
        aliases: list[str] = []
        for start, end in re.findall(r"`([^`]+)`–`([^`]+)`", part):
            stem, lo, hi = start[:-1], start[-1], end[-1]
            aliases += [stem + chr(c) for c in range(ord(lo), ord(hi) + 1)]
        part = re.sub(r"`[^`]+`–`[^`]+`", "", part)
        aliases += [a for a in re.findall(r"`([^`]+)`", part) if not a.startswith("-") and "/" not in a and "," not in a]
        assert aliases
        for alias in aliases:
            physical, _zones, _canon = resolve_building_targets(campus, alias)
            assert physical, f"SKILL.md alias {alias!r} does not resolve on {campus}"


_REVIEW_ID = re.compile(r"(?<![A-Za-z0-9])(?:[QqRr]\d{2}|review_v\d+)(?![0-9A-Za-z])|§")


def test_no_review_ids_or_doc_section_refs_in_code() -> None:
    hits = [
        f"{p.relative_to(ROOT)}:{i}"
        for p in sorted([*ROOT.glob("src/**/*.py"), *ROOT.glob("tests/**/*.py")])
        if p.name != "test_repo_contracts.py"
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if _REVIEW_ID.search(line)
    ]
    assert not hits, f"review IDs / § refs rot; describe the behavior instead: {hits[:10]}"


def _github_heading_slug(heading: str) -> str:
    s = heading.strip().lower()
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"[`*_~]", "", s)
    s = re.sub(r"[^\w\u4e00-\u9fff -]", "", s)
    return s.replace(" ", "-")


def test_markdown_relative_links_resolve() -> None:
    md_files = sorted([*ROOT.glob("*.md"), *ROOT.glob("docs/**/*.md"), *ROOT.glob("skills/**/*.md"), *ROOT.glob(".github/**/*.md")])
    headings: dict[Path, set[str]] = {}
    for md in md_files:
        headings[md.resolve()] = {
            _github_heading_slug(m.group(1))
            for m in re.finditer(r"^#{1,6}\s+(.+)$", md.read_text(encoding="utf-8"), flags=re.M)
        }

    broken = []
    for md in md_files:
        for target, frag in re.findall(r"\]\(([^)#\s]*)(?:#([^)\s]+))?\)", md.read_text(encoding="utf-8")):
            if "://" in target or target.startswith("mailto:"):
                continue
            dest = (md.parent / target).resolve() if target else md.resolve()
            if not dest.exists():
                broken.append(f"{md.relative_to(ROOT)} -> {target}")
                continue
            if frag and dest.suffix == ".md" and not re.fullmatch(r"L\d+(?:-L\d+)?", frag):
                if frag not in headings.get(dest, set()):
                    broken.append(f"{md.relative_to(ROOT)} -> {target}#{frag}")
    assert not broken, broken


def test_docs_and_skills_contain_no_local_absolute_paths() -> None:
    """Docs and Skill files must never embed local user absolute paths."""
    abs_path_re = re.compile(r"/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/|C:\\Users\\")
    doc_path_hits = []
    for md in sorted([*ROOT.glob("*.md"), *ROOT.glob("docs/**/*.md"), *ROOT.glob("skills/**/*.md"), *ROOT.glob(".github/**/*.md")]):
        for i, ln in enumerate(md.read_text(encoding="utf-8").splitlines(), 1):
            if abs_path_re.search(ln):
                doc_path_hits.append(f"{md.relative_to(ROOT)}:{i}")
    assert not doc_path_hits, f"docs/skills must not embed local absolute paths: {doc_path_hits}"


def test_public_docs_have_no_accidental_gfm_strikethrough() -> None:
    """Reject paired unbackticked ASCII `~` on one line in public docs, which GFM renders as <del>."""
    public_mds = [
        p
        for p in (
            ROOT / "README.md",
            ROOT / "docs" / "architecture.md",
            ROOT / "docs" / "nwpu-api.md",
            ROOT / ".github" / "CONTRIBUTING.md",
            ROOT / ".github" / "SECURITY.md",
        )
        if p.exists()
    ]
    hits = []
    for md in public_mds:
        no_fenced = re.sub(r"```.*?```", "", md.read_text(encoding="utf-8"), flags=re.S)
        no_code = re.sub(r"`[^`]+`", "", no_fenced)
        for idx, line in enumerate(no_code.splitlines(), 1):
            if line.count("~") >= 2:
                hits.append(f"{md.relative_to(ROOT)}:{idx}")
    assert not hits, f"paired unbackticked `~` triggers GFM strikethrough (<del>); use `–` or `约`: {hits}"


def test_tracked_files_contain_no_hardcoded_jwt() -> None:
    """Git-tracked files must never contain hardcoded JWT tokens."""
    proc = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        pytest.skip("not a git checkout")
    jwt_re = re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.")
    jwt_hits = []
    for rel in proc.stdout.splitlines():
        fp = ROOT / rel
        if fp.is_file() and jwt_re.search(fp.read_text(encoding="utf-8", errors="ignore")):
            jwt_hits.append(rel)
    assert not jwt_hits, f"hardcoded JWT found in tracked files: {jwt_hits}"


def test_src_url_literals_target_nwpu_or_loopback_only() -> None:
    """Plain http(s) URL literals in src/ may only target *.nwpu.edu.cn or loopback 127.0.0.1."""
    bad_urls = []
    for py_path in sorted((ROOT / "src" / "nwpu_campus").glob("*.py")):
        for node in ast.walk(ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for raw_url in re.findall(r"https?://[^\s'\"`)}>]+", node.value):
                    host = (urllib.parse.urlsplit(raw_url).hostname or "").lower()
                    if not host or "{" in host:
                        continue
                    if host != "127.0.0.1" and host != "nwpu.edu.cn" and not host.endswith(".nwpu.edu.cn"):
                        bad_urls.append(f"{py_path.name}:{node.lineno}->{raw_url}")
    assert not bad_urls, f"src URL literals must only target *.nwpu.edu.cn or 127.0.0.1: {bad_urls}"


def test_no_decorative_divider_comments_in_code() -> None:
    """Forbid decorative divider comments (`----` / `====`) in src and tests."""
    divider_re = re.compile(r"[-=]{4,}")
    divider_hits = []
    for py_path in sorted([*ROOT.glob("src/**/*.py"), *ROOT.glob("tests/**/*.py")]):
        if py_path.name == "test_repo_contracts.py":
            continue
        for tok in tokenize.generate_tokens(io.StringIO(py_path.read_text(encoding="utf-8")).readline):
            if tok.type == tokenize.COMMENT and divider_re.search(tok.string):
                divider_hits.append(f"{py_path.relative_to(ROOT)}:{tok.start[0]}")
    assert not divider_hits, f"decorative divider comments forbidden: {divider_hits[:10]}"


def test_no_runtime_artifacts_tracked() -> None:
    proc = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        pytest.skip("not a git checkout")
    bad = [f for f in proc.stdout.splitlines() if re.search(r"(^|/)(uv\.lock|\.DS_Store|\.local/|__pycache__/)", f)]
    assert not bad, bad


def test_unit_tests_cannot_reach_real_credential_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    guarded_run = auth_mod.subprocess.run
    expected_home = str(tmp_path / "home")
    monkeypatch.setenv("NWPU_CAMPUS_TEST_TEMP_VAR", "1")
    monkeypatch.undo()
    assert auth_mod.subprocess.run is guarded_run
    assert os.environ.get("HOME") == expected_home
    for backend in (auth_mod.MacOSSecurityBackend(), auth_mod.KeyringBackend()):
        with pytest.raises(pytest.fail.Exception, match="credential store"):
            backend.get_token()


def test_public_api_exports_and_version_match_pyproject() -> None:
    import importlib
    import tomllib

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pkg = importlib.import_module("nwpu_campus")
    assert pkg.__version__ == pyproject["project"]["version"]

    for mod_name in (
        "nwpu_campus",
        "nwpu_campus.campus",
        "nwpu_campus.paths",
        "nwpu_campus.axxt",
        "nwpu_campus.auth",
        "nwpu_campus.sites",
        "nwpu_campus.browser",
    ):
        mod = importlib.import_module(mod_name)
        exports = getattr(mod, "__all__", None)
        assert isinstance(exports, list) and exports, f"{mod_name} must define non-empty __all__"
        assert len(exports) == len(set(exports)), f"{mod_name}.__all__ has duplicate names"
        missing = [name for name in exports if not hasattr(mod, name)]
        assert not missing, f"{mod_name}.__all__ lists missing symbols: {missing}"


def test_installer_scripts_and_readme_contracts() -> None:
    import stat
    import tomllib

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    repo_url = pyproject["project"]["urls"]["Repository"].rstrip("/")
    expected_zip = f"{repo_url}/archive/refs/heads/main.zip"

    sh_path = ROOT / "scripts" / "install.sh"
    ps1_path = ROOT / "scripts" / "install.ps1"
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    assert sh_path.is_file() and ps1_path.is_file()
    sh_bytes = sh_path.read_bytes()
    ps1_bytes = ps1_path.read_bytes()

    assert b"\r" not in sh_bytes, "scripts/install.sh must use LF line endings"
    assert sh_bytes.startswith(b"#!/bin/sh\n"), "scripts/install.sh must start with POSIX #!/bin/sh"
    assert sh_bytes.isascii(), "scripts/install.sh must be pure ASCII"
    assert ps1_bytes.isascii(), "scripts/install.ps1 must be pure ASCII (no BOM/non-ASCII for Windows PS 5.1)"
    if os.name != "nt":
        assert sh_path.stat().st_mode & stat.S_IXUSR, "scripts/install.sh must be executable"

    sh_text = sh_bytes.decode("ascii")
    ps1_text = ps1_bytes.decode("ascii")

    # PS 5.1 compatibility: forbid PS 7-only operators and any `exit` keyword (breaks `irm | iex`).
    assert "??" not in ps1_text and "&&" not in ps1_text and "||" not in ps1_text
    ps1_no_comments = "\n".join(line.split("#", 1)[0] for line in ps1_text.splitlines())
    ps1_no_strings = re.sub(r"'[^']*'|\"[^\"]*\"", "", ps1_no_comments)
    assert not re.search(r"(?<![A-Za-z0-9_-])exit\b", ps1_no_strings, flags=re.IGNORECASE), (
        "install.ps1 must not call exit (breaks irm | iex)"
    )

    # Default archive URL stays single-source-of-truth across pyproject, scripts, and README.
    assert expected_zip in sh_text
    assert expected_zip in ps1_text
    assert expected_zip in readme

    # Raw script URLs in README resolve to tracked files in this repo.
    raw_prefix = repo_url.replace("https://github.com/", "https://raw.githubusercontent.com/") + "/main/"
    raw_refs = re.findall(re.escape(raw_prefix) + r"([^\s\"'`)]+)", readme)
    assert "scripts/install.sh" in raw_refs and "scripts/install.ps1" in raw_refs
    for rel in raw_refs:
        assert (ROOT / rel).is_file(), f"README raw URL points to missing file: {rel}"

    # Safety allowlist for URLs and forbidden commands inside installer scripts.
    allowed_url_prefixes = (f"{repo_url}/", "https://astral.sh/uv/")
    forbidden_patterns = (
        r"\bsudo\b",
        r"\bplaywright\s+install\b",
        r"--force\b",
        r"--reinstall\b",
        r"\bauth\s+logout\b",
        r"\bnwpu-campus\s+status\b",
    )
    for label, text in (("install.sh", sh_text), ("install.ps1", ps1_text)):
        for url in re.findall(r"https?://[^\s'\"`)]+", text):
            assert url.startswith(allowed_url_prefixes), f"{label} has disallowed URL: {url}"
        for pat in forbidden_patterns:
            assert not re.search(pat, text), f"{label} matches forbidden pattern {pat!r}"

    # AI-assisted install prompt in README must keep the credential boundary explicit.
    text_blocks = re.findall(r"```text\n(.*?)```", readme, flags=re.S)
    assert text_blocks, "README.md should include an AI-assisted install prompt block"
    prompt_block = "\n".join(text_blocks)
    assert "auth login" in prompt_block and "密码" in prompt_block and expected_zip in prompt_block
