from __future__ import annotations

import io
import tarfile
import zipfile
from pathlib import Path

import pytest

from tools import installed_wheel_smoke, release_gate

VERSION = "0.3.0"  # historical synthetic release-gate fixture
STAGED_PROJECT_VERSION = "0.4.1"


def test_wheel_extension_check_ignores_user_deployment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from chatgpt_web_adapter import browser_native_install

    packaged = tmp_path / "wheel-extension"
    packaged.mkdir()
    monkeypatch.setattr(
        browser_native_install,
        "packaged_browser_native_extension_dir",
        lambda: packaged,
    )

    def reject_user_deployment() -> Path:
        raise AssertionError("installed user deployment must not be consulted")

    monkeypatch.setattr(
        browser_native_install, "browser_native_extension_dir", reject_user_deployment
    )
    assert installed_wheel_smoke._packaged_extension_dir() == packaged.resolve()


def _root(tmp_path: Path, *, changelog: str = "# Changelog\n\n## Unreleased\n") -> Path:
    root = tmp_path / "repo"
    extension = root / "src" / "chatgpt_web_adapter" / "browser_native_extension"
    extension.mkdir(parents=True)
    (extension / "manifest.json").write_text("{}\n", encoding="utf-8")
    (extension / "service_worker.js").write_text("// worker\n", encoding="utf-8")
    (extension / "extra.js").write_text("// extra\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[project]\nname = "chatgpt-web-adapter"\nversion = "0.3.0"\n',
        encoding="utf-8",
    )
    (root / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    return root


def _entry_points_text(*, broken: bool = False) -> str:
    target = (
        "chatgpt_web_adapter.cli:main" if broken else "chatgpt_web_adapter.cli_v02:main"
    )
    return (
        "[console_scripts]\n"
        f"cwa = {target}\n"
        f"chatgpt-web-adapter = {target}\n"
        "chatgpt-web-adapter-native-host = chatgpt_web_adapter.browser_native_host:main\n"
        "qwen-web-adapter-native-host = chatgpt_web_adapter.qwen_native:host_main\n"
    )


def _write_dist(
    root: Path, *, broken_entry_points: bool = False, omit_extra_js: bool = False
) -> Path:
    dist = root / "dist"
    dist.mkdir()
    wheel = dist / f"chatgpt_web_adapter-{VERSION}-py3-none-any.whl"
    dist_info = f"chatgpt_web_adapter-{VERSION}.dist-info"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(
            f"{dist_info}/METADATA", f"Name: chatgpt-web-adapter\nVersion: {VERSION}\n"
        )
        archive.writestr(
            f"{dist_info}/entry_points.txt",
            _entry_points_text(broken=broken_entry_points),
        )
        for required in release_gate.REQUIRED_WHEEL_FILES:
            archive.writestr(required, "x\n")
        if not omit_extra_js:
            archive.writestr(
                "chatgpt_web_adapter/browser_native_extension/extra.js", "x\n"
            )
    sdist = dist / f"chatgpt_web_adapter-{VERSION}.tar.gz"
    root_name = f"chatgpt_web_adapter-{VERSION}"
    with tarfile.open(sdist, "w:gz") as archive:
        for suffix in release_gate.REQUIRED_SDIST_SUFFIXES:
            info = tarfile.TarInfo(root_name + suffix)
            payload = b"x\n"
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    return dist


def test_repository_package_version_is_staged_for_0_4() -> None:
    repo = Path(__file__).resolve().parents[1]
    assert (
        release_gate.project_version(repo / "pyproject.toml") == STAGED_PROJECT_VERSION
    )


def test_candidate_gate_allows_changelog_finalization_to_remain_separate(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    report = release_gate.run_release_gate(root=root)
    assert report["ok"] is True
    assert report["version"] == VERSION
    assert report["tag"] is None
    assert report["changelog_release_date"] is None


def test_tagged_gate_requires_dated_changelog(tmp_path: Path) -> None:
    root = _root(tmp_path)
    with pytest.raises(release_gate.ReleaseGateError, match="CHANGELOG"):
        release_gate.run_release_gate(root=root, tag="v0.3.0")


def test_tagged_gate_requires_exact_version_match(tmp_path: Path) -> None:
    root = _root(tmp_path, changelog="# Changelog\n\n## 0.3.0 - 2026-09-01\n")
    with pytest.raises(release_gate.ReleaseGateError, match="tag/version mismatch"):
        release_gate.run_release_gate(root=root, tag="v0.3.1")
    report = release_gate.run_release_gate(root=root, tag="refs/tags/v0.3.0")
    assert report["tag"] == VERSION
    assert report["changelog_release_date"] == "2026-09-01"


@pytest.mark.parametrize(
    ("requirements", "expected"),
    [
        (['zendriver==0.15.3; extra == "browser"'], True),
        (["zendriver==0.15.3; extra == 'browser'"], True),
        (['zendriver==0.15.3; extra == "test"'], False),
        (["zendriver==0.15.3"], False),
        (['not-zendriver==0.15.3; extra == "browser"'], False),
        ([], False),
    ],
)
def test_browser_extra_requirement_is_scoped_to_browser(
    requirements: list[str], expected: bool
) -> None:
    assert (
        installed_wheel_smoke._has_browser_extra_requirement(requirements) is expected
    )


def test_installed_wheel_browser_validator_fails_without_extra_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        installed_wheel_smoke.importlib.metadata,
        "requires",
        lambda _project: [],
    )
    with pytest.raises(RuntimeError, match="browser extra metadata"):
        installed_wheel_smoke._validate_browser_extra()


def test_installed_smoke_normalizes_release_tag_versions() -> None:
    assert installed_wheel_smoke.normalize_expected_version("0.3.0") == VERSION
    assert installed_wheel_smoke.normalize_expected_version("v0.3.0") == VERSION
    assert (
        installed_wheel_smoke.normalize_expected_version("refs/tags/v0.3.0") == VERSION
    )


def test_installed_smoke_can_derive_expected_version_from_source_pyproject(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    assert (
        installed_wheel_smoke.source_project_version(root / "pyproject.toml") == VERSION
    )


def test_installed_smoke_source_version_parser_is_project_scoped(
    tmp_path: Path,
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        'version = "9.9.9"\n\n'
        "[project]\n"
        'name = "chatgpt-web-adapter"\n'
        'version = "0.3.0"\n\n'
        "[tool.example]\n"
        'version = "8.8.8"\n',
        encoding="utf-8",
    )
    assert installed_wheel_smoke.source_project_version(pyproject) == VERSION


def test_pep561_and_primary_http_are_release_gate_requirements() -> None:
    assert "chatgpt_web_adapter/py.typed" in release_gate.REQUIRED_WHEEL_FILES
    assert "/src/chatgpt_web_adapter/py.typed" in release_gate.REQUIRED_SDIST_SUFFIXES
    assert (
        "BrowserlessHTTPClient" in installed_wheel_smoke.REQUIRED_PRIMARY_ROOT_EXPORTS
    )

    root = Path(__file__).resolve().parents[1]
    assert (root / "src" / "chatgpt_web_adapter" / "py.typed").is_file()
    assert '"py.typed"' in (root / "pyproject.toml").read_text(encoding="utf-8")


def test_release_gate_rejects_wheel_missing_pep561_marker(tmp_path: Path) -> None:
    root = _root(tmp_path)
    dist = _write_dist(root)
    wheel = next(dist.glob("*.whl"))
    with zipfile.ZipFile(wheel) as archive:
        retained = {
            name: archive.read(name)
            for name in archive.namelist()
            if name != "chatgpt_web_adapter/py.typed"
        }
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, contents in retained.items():
            archive.writestr(name, contents)
    with pytest.raises(release_gate.ReleaseGateError, match="py.typed"):
        release_gate.verify_wheel(wheel, root=root, version=VERSION)


def test_release_gate_rejects_sdist_missing_pep561_marker(tmp_path: Path) -> None:
    root = _root(tmp_path)
    dist = _write_dist(root)
    sdist = next(dist.glob("*.tar.gz"))
    with tarfile.open(sdist, "r:gz") as archive:
        retained = [
            (member.name, archive.extractfile(member).read())
            for member in archive.getmembers()
            if member.isfile()
            and not member.name.endswith("/src/chatgpt_web_adapter/py.typed")
        ]
    with tarfile.open(sdist, "w:gz") as archive:
        for name, contents in retained:
            member = tarfile.TarInfo(name)
            member.size = len(contents)
            archive.addfile(member, io.BytesIO(contents))
    with pytest.raises(release_gate.ReleaseGateError, match="py.typed"):
        release_gate.verify_sdist(sdist, version=VERSION)


def test_post_0_3_modules_required_in_wheel_and_sdist() -> None:
    for name in (
        "client.py",
        "browserless_http.py",
        "deep_research.py",
        "generated_images.py",
        "generated_artifact_handoff.py",
    ):
        assert f"chatgpt_web_adapter/{name}" in release_gate.REQUIRED_WHEEL_FILES
        assert (
            f"/src/chatgpt_web_adapter/{name}" in release_gate.REQUIRED_SDIST_SUFFIXES
        )


def test_installed_smoke_checks_all_four_console_scripts() -> None:
    assert len(installed_wheel_smoke.EXPECTED_ENTRY_POINTS) == 4
    assert (
        installed_wheel_smoke.EXPECTED_ENTRY_POINTS["qwen-web-adapter-native-host"]
        == release_gate.EXPECTED_ENTRY_POINTS["qwen-web-adapter-native-host"]
    )


def test_candidate_installed_sdk_contract_matches_source() -> None:
    import chatgpt_web_adapter as package

    report = installed_wheel_smoke._validate_post_0_3_candidate_surface(
        Path(package.__file__).resolve().parent
    )
    assert report == {
        "modules": 5,
        "methods": [
            "get_deep_research",
            "get_generated_images",
            "handoff_generated_artifact",
        ],
    }


def test_candidate_installed_sdk_fails_closed_on_method_drift(monkeypatch) -> None:
    import chatgpt_web_adapter as package
    from chatgpt_web_adapter.client import ChatGPTWebClient

    monkeypatch.delattr(ChatGPTWebClient, "get_generated_images")
    with pytest.raises(RuntimeError, match="ChatGPT client method mismatch"):
        installed_wheel_smoke._validate_post_0_3_candidate_surface(
            Path(package.__file__).resolve().parent
        )


def test_candidate_installed_sdk_rejects_unexpected_module_origin() -> None:
    import chatgpt_web_adapter as package

    with pytest.raises(RuntimeError, match="not from installed package"):
        installed_wheel_smoke._validate_post_0_3_candidate_surface(
            Path(package.__file__).resolve().parent / "another-root"
        )


def test_release_gate_accepts_complete_wheel_and_sdist(tmp_path: Path) -> None:
    root = _root(tmp_path)
    dist = _write_dist(root)
    report = release_gate.run_release_gate(root=root, dist_dir=dist)
    assert report["artifacts"]["wheel"]["filename"].endswith(".whl")
    assert report["artifacts"]["wheel"]["extension_files"] == 3
    assert report["artifacts"]["sdist"]["filename"].endswith(".tar.gz")


def test_release_gate_rejects_omitted_extension_package_data(tmp_path: Path) -> None:
    root = _root(tmp_path)
    dist = _write_dist(root, omit_extra_js=True)
    with pytest.raises(
        release_gate.ReleaseGateError, match="omitted packaged browser extension"
    ):
        release_gate.run_release_gate(root=root, dist_dir=dist)


def test_release_gate_rejects_console_entrypoint_drift(tmp_path: Path) -> None:
    root = _root(tmp_path)
    dist = _write_dist(root, broken_entry_points=True)
    with pytest.raises(
        release_gate.ReleaseGateError, match="console entry points mismatch"
    ):
        release_gate.run_release_gate(root=root, dist_dir=dist)


def test_release_gate_rejects_ambiguous_distribution_set(tmp_path: Path) -> None:
    root = _root(tmp_path)
    dist = _write_dist(root)
    (dist / "extra.whl").write_bytes(b"not-a-wheel")
    with pytest.raises(release_gate.ReleaseGateError, match="exactly one wheel"):
        release_gate.run_release_gate(root=root, dist_dir=dist)


def test_pyproject_freezes_console_scripts_and_extension_package_data() -> None:
    text = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(
        encoding="utf-8"
    )
    assert 'version = "0.4.1"' in text
    assert 'cwa = "chatgpt_web_adapter.cli_v02:main"' in text
    assert 'chatgpt-web-adapter = "chatgpt_web_adapter.cli_v02:main"' in text
    assert (
        'chatgpt-web-adapter-native-host = "chatgpt_web_adapter.browser_native_host:main"'
        in text
    )
    assert (
        'qwen-web-adapter-native-host = "chatgpt_web_adapter.qwen_native:host_main"'
        in text
    )
    assert '"qwen_native_worker.js"' in text
    assert '"browser_native_extension/*.json"' in text
    assert '"browser_native_extension/*.js"' in text


def test_ci_builds_once_then_smokes_exact_wheel_on_linux_and_windows() -> None:
    text = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"
    ).read_text(encoding="utf-8")
    assert "python tools/release_gate.py --dist-dir dist" in text
    assert "actions/upload-artifact@v4" in text
    assert "actions/download-artifact@v4" in text
    assert "installed-wheel-smoke:" in text
    assert "ubuntu-latest" in text and "windows-latest" in text
    assert '"3.10"' in text and '"3.14"' in text
    assert "python tools/installed_wheel_smoke.py --wheel-dir dist" in text
    assert "--expected-version 0.2.0" not in text
    assert "--expected-version 0.3.0" not in text


def test_publish_workflow_gates_tag_and_exact_wheel_before_upload() -> None:
    text = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "publish.yml"
    ).read_text(encoding="utf-8")
    tag_gate = text.index("python tools/release_gate.py")
    wheel_smoke = text.index("python tools/installed_wheel_smoke.py")
    publish = text.index("pypa/gh-action-pypi-publish@release/v1")
    assert "github.event.release.tag_name" in text
    assert '--expected-version "${{ github.event.release.tag_name }}"' in text
    assert tag_gate < wheel_smoke < publish


def test_readme_and_release_checklist_present_0_3_user_and_release_contracts() -> None:
    root = Path(__file__).resolve().parents[1]
    readme = (root / "README.md").read_text(encoding="utf-8")
    checklist = (root / "docs" / "release_checklist.md").read_text(encoding="utf-8")
    for command in (
        "cwa doctor",
        "cwa status",
        "cwa capabilities",
        "cwa send",
        "cwa messages",
        "cwa snapshot",
        "cwa export",
    ):
        assert command in readme
    assert (
        "GitHub tag version == pyproject package version == dated CHANGELOG release heading"
        in readme
    )
    assert "installed-wheel smoke" in checklist
    assert "Post-publish verification" in checklist
    assert "v0.4.0" in checklist
