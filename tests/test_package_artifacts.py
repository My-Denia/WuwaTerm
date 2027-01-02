from __future__ import annotations

import io
import tarfile
import zipfile
from pathlib import Path

from scripts.check_package_artifacts import (
    audit_sdist,
    audit_wheel,
    declared_version,
    forbidden_member_reason,
    main,
)

VERSION = "9.9.9"
DIST_INFO = f"wuwaterm-{VERSION}.dist-info"
SDIST_ROOT = f"wuwaterm-{VERSION}"

WHEEL_METADATA = f"Metadata-Version: 2.1\nName: wuwaterm\nVersion: {VERSION}\n"
ENTRY_POINTS = (
    "[console_scripts]\n"
    "wuwaterm = wuwaterm.cli:main\n"
    "wuwaterm-api = wuwaterm_api.cli:main\n"
    "wuwaterm-core = wuwaterm.core_cli:main\n"
)


def build_wheel(
    path: Path,
    *,
    extra: dict[str, str] | None = None,
    version: str = VERSION,
    omit: set[str] | None = None,
) -> Path:
    dist_info = f"wuwaterm-{version}.dist-info"
    members = {
        "wuwaterm/__init__.py": "",
        "wuwaterm/cli.py": "def main():\n    return 0\n",
        "wuwaterm/core_cli.py": "",
        "wuwaterm/application.py": "",
        "wuwaterm/cjk_span.py": "",
        "wuwaterm/cjk_words.txt": "",
        "wuwaterm/community_expressions.json": "",
        "wuwaterm/curated_aliases.json": "",
        "wuwaterm/curated_translation_notes.json": "",
        "wuwaterm/knowledge_probes.py": "",
        "wuwaterm/name_boundary.json": "",
        "wuwaterm/protected_text.py": "",
        "wuwaterm_api/__init__.py": "",
        "wuwaterm_api/app.py": "",
        "wuwaterm_api/auth.py": "",
        "wuwaterm_api/cli.py": "",
        "wuwaterm_api/dependencies.py": "",
        "wuwaterm_api/errors.py": "",
        "wuwaterm_api/metrics.py": "",
        "wuwaterm_api/request_record.py": "",
        "wuwaterm_api/routes/__init__.py": "",
        "wuwaterm_api/routes/dictionary.py": "",
        "wuwaterm_api/routes/review.py": "",
        "wuwaterm_api/routes/system.py": "",
        "wuwaterm_api/routes/translate.py": "",
        "wuwaterm_api/schemas.py": "",
        "wuwaterm_api/settings.py": "",
        f"{dist_info}/METADATA": WHEEL_METADATA,
        f"{dist_info}/entry_points.txt": ENTRY_POINTS,
        f"{dist_info}/RECORD": "",
    }
    members.update(extra or {})
    for name in omit or set():
        members.pop(name, None)
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in members.items():
            archive.writestr(name, text)
    return path


def build_sdist(
    path: Path,
    *,
    extra: dict[str, str] | None = None,
    version: str = VERSION,
    omit: set[str] | None = None,
) -> Path:
    root = f"wuwaterm-{version}"
    members = {
        f"{root}/pyproject.toml": "[project]\nname = 'wuwaterm'\n",
        f"{root}/PKG-INFO": WHEEL_METADATA,
        f"{root}/src/wuwaterm/__init__.py": "",
        f"{root}/src/wuwaterm/cli.py": "",
        f"{root}/src/wuwaterm/core_cli.py": "",
        f"{root}/src/wuwaterm/application.py": "",
        f"{root}/src/wuwaterm/cjk_span.py": "",
        f"{root}/src/wuwaterm/cjk_words.txt": "",
        f"{root}/src/wuwaterm/community_expressions.json": "",
        f"{root}/src/wuwaterm/curated_aliases.json": "",
        f"{root}/src/wuwaterm/curated_translation_notes.json": "",
        f"{root}/src/wuwaterm/knowledge_probes.py": "",
        f"{root}/src/wuwaterm/name_boundary.json": "",
        f"{root}/src/wuwaterm/protected_text.py": "",
        f"{root}/src/wuwaterm_api/__init__.py": "",
        f"{root}/src/wuwaterm_api/app.py": "",
        f"{root}/src/wuwaterm_api/auth.py": "",
        f"{root}/src/wuwaterm_api/cli.py": "",
        f"{root}/src/wuwaterm_api/dependencies.py": "",
        f"{root}/src/wuwaterm_api/errors.py": "",
        f"{root}/src/wuwaterm_api/metrics.py": "",
        f"{root}/src/wuwaterm_api/request_record.py": "",
        f"{root}/src/wuwaterm_api/routes/__init__.py": "",
        f"{root}/src/wuwaterm_api/routes/dictionary.py": "",
        f"{root}/src/wuwaterm_api/routes/review.py": "",
        f"{root}/src/wuwaterm_api/routes/system.py": "",
        f"{root}/src/wuwaterm_api/routes/translate.py": "",
        f"{root}/src/wuwaterm_api/schemas.py": "",
        f"{root}/src/wuwaterm_api/settings.py": "",
    }
    members.update(extra or {})
    for name in omit or set():
        members.pop(name, None)
    with tarfile.open(path, "w:gz") as archive:
        for name, text in members.items():
            data = text.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return path


def test_declared_version_matches_pyproject():
    root = Path(__file__).resolve().parents[1]
    text = (root / "pyproject.toml").read_text(encoding="utf-8")
    assert f'version = "{declared_version()}"' in text


def test_forbidden_member_reasons():
    assert forbidden_member_reason("wuwaterm/terms.db")
    assert forbidden_member_reason("wuwaterm/dump.sqlite3")
    assert forbidden_member_reason("data/terms.db")
    assert forbidden_member_reason("state/chat_settings.json")
    assert forbidden_member_reason("TextMap/en/MultiText.json")
    assert forbidden_member_reason("Textmaps/en/MultiText.json")
    assert forbidden_member_reason("ConfigDB/RoleInfo.json")
    assert forbidden_member_reason("BinData/role.json")
    assert forbidden_member_reason("goal-runs/run/plan.md")
    assert forbidden_member_reason(".deployments/abc.json")
    assert forbidden_member_reason("deploy/vps-update.sh")
    assert forbidden_member_reason("tests/test_bot.py")
    assert forbidden_member_reason(".env")
    assert forbidden_member_reason(".env.example")
    assert forbidden_member_reason(".deploy_commit")
    assert forbidden_member_reason("chat_settings.json")
    assert forbidden_member_reason("channel_replies.json")
    assert forbidden_member_reason(".chat_settings.tmp")
    assert forbidden_member_reason("wuwaterm/server.pem")
    assert forbidden_member_reason("run.log")
    assert forbidden_member_reason("data/wutheringdata/README.md")
    assert forbidden_member_reason("vendor/WutheringData/file.json")
    assert forbidden_member_reason("vps.credential.xml")
    # The desktop client is never published; it must not ride along in a
    # server distribution if the packaging configuration ever widens.
    assert forbidden_member_reason("wuwaterm_client/app.py")
    assert forbidden_member_reason("src/wuwaterm_client/__init__.py")


def test_forbidden_member_is_case_insensitive():
    assert forbidden_member_reason("wuwaterm/terms.DB")
    assert forbidden_member_reason("wuwaterm/key.PEM")
    assert forbidden_member_reason("TEXTMAP/en/MultiText.json")
    assert forbidden_member_reason("textmap/en/MultiText.json")
    assert forbidden_member_reason("Data/terms.db")
    assert forbidden_member_reason(".ENV")


def test_forbidden_member_allows_normal_source():
    assert forbidden_member_reason("wuwaterm/__init__.py") is None
    assert forbidden_member_reason("wuwaterm/data_source.py") is None
    assert forbidden_member_reason("src/wuwaterm/db.py") is None
    assert forbidden_member_reason("README.md") is None
    assert forbidden_member_reason(f"{DIST_INFO}/METADATA") is None


def test_clean_wheel_and_sdist_pass(tmp_path: Path):
    wheel = build_wheel(tmp_path / f"wuwaterm-{VERSION}-py3-none-any.whl")
    sdist = build_sdist(tmp_path / f"wuwaterm-{VERSION}.tar.gz")
    assert audit_wheel(wheel, VERSION) == []
    assert audit_sdist(sdist, VERSION) == []
    assert (
        main([str(wheel), str(sdist), "--expect-version", VERSION]) == 0
    )


def test_wheel_with_forbidden_member_fails(tmp_path: Path):
    wheel = build_wheel(
        tmp_path / "bad.whl", extra={"wuwaterm/terms.db": "sqlite"}
    )
    failures = audit_wheel(wheel, VERSION)
    assert any("forbidden file type" in f for f in failures)


def test_wheel_missing_required_member_fails(tmp_path: Path):
    wheel = build_wheel(tmp_path / "bad.whl", omit={"wuwaterm/application.py"})
    failures = audit_wheel(wheel, VERSION)
    assert any("missing required member: wuwaterm/application.py" in f for f in failures)


def test_wheel_and_sdist_missing_cjk_words_fail(tmp_path: Path):
    wheel = build_wheel(tmp_path / "bad.whl", omit={"wuwaterm/cjk_words.txt"})
    wheel_failures = audit_wheel(wheel, VERSION)
    assert any("missing required member: wuwaterm/cjk_words.txt" in f for f in wheel_failures)

    sdist = build_sdist(tmp_path / "bad.tar.gz", omit={f"{SDIST_ROOT}/src/wuwaterm/cjk_words.txt"})
    sdist_failures = audit_sdist(sdist, VERSION)
    assert any("missing required member: src/wuwaterm/cjk_words.txt" in f for f in sdist_failures)


def test_wheel_missing_api_package_member_fails(tmp_path: Path):
    for member in (
        "wuwaterm_api/__init__.py",
        "wuwaterm_api/app.py",
        "wuwaterm_api/auth.py",
        "wuwaterm_api/cli.py",
        "wuwaterm_api/errors.py",
        "wuwaterm_api/settings.py",
        "wuwaterm_api/dependencies.py",
        "wuwaterm_api/request_record.py",
        "wuwaterm_api/routes/review.py",
    ):
        wheel = build_wheel(tmp_path / "bad.whl", omit={member})
        failures = audit_wheel(wheel, VERSION)
        assert any(f"missing required member: {member}" in f for f in failures), member


def test_wheel_version_mismatch_fails(tmp_path: Path):
    wheel = build_wheel(tmp_path / "bad.whl")
    failures = audit_wheel(wheel, "1.0.0")
    assert any("METADATA" in f or "dist-info" in f for f in failures)


def test_wheel_missing_entry_point_fails(tmp_path: Path):
    wheel = build_wheel(
        tmp_path / "bad.whl",
        extra={f"{DIST_INFO}/entry_points.txt": "[console_scripts]\n"},
    )
    failures = audit_wheel(wheel, VERSION)
    assert any("entry_points.txt lacks" in f for f in failures)


def test_sdist_with_forbidden_member_fails(tmp_path: Path):
    sdist = build_sdist(
        tmp_path / "bad.tar.gz",
        extra={f"{SDIST_ROOT}/data/terms.db": "sqlite"},
    )
    failures = audit_sdist(sdist, VERSION)
    assert f"{sdist.name}: forbidden file type: data/terms.db" in failures


def test_sdist_env_file_fails(tmp_path: Path):
    sdist = build_sdist(
        tmp_path / "bad.tar.gz", extra={f"{SDIST_ROOT}/.env": "TOKEN=x"}
    )
    failures = audit_sdist(sdist, VERSION)
    assert any("forbidden file name" in f for f in failures)


def test_sdist_root_dir_version_drift_fails(tmp_path: Path):
    sdist = build_sdist(tmp_path / "bad.tar.gz", version="0.0.1")
    failures = audit_sdist(sdist, VERSION)
    assert any("outside" in f for f in failures)


def test_sdist_link_member_fails(tmp_path: Path):
    path = tmp_path / "bad.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        data = b""
        info = tarfile.TarInfo(f"{SDIST_ROOT}/PKG-INFO")
        info.size = 0
        archive.addfile(info, io.BytesIO(data))
        link = tarfile.TarInfo(f"{SDIST_ROOT}/src/wuwaterm/evil")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        archive.addfile(link)
    failures = audit_sdist(path, VERSION)
    assert any("link member not allowed" in f for f in failures)


def test_main_requires_wheel_and_sdist(tmp_path: Path):
    wheel = build_wheel(tmp_path / f"wuwaterm-{VERSION}-py3-none-any.whl")
    assert main([str(wheel), "--expect-version", VERSION]) == 1


def test_main_reports_missing_artifact(tmp_path: Path):
    assert main([str(tmp_path / "absent.whl"), "--expect-version", VERSION]) == 1


def test_main_rejects_noncanonical_version(tmp_path: Path):
    wheel = build_wheel(tmp_path / f"wuwaterm-{VERSION}-py3-none-any.whl")
    sdist = build_sdist(tmp_path / f"wuwaterm-{VERSION}.tar.gz")
    assert main([str(wheel), str(sdist), "--expect-version", "1.0-1"]) == 1
