from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_architecture_boundaries.py"


def test_architecture_boundary_script_passes_on_shipped_tree():
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert "architecture boundary guard ok" in result.stdout


def test_shipped_modules_are_fully_classified():
    from scripts import check_architecture_boundaries as cab

    modules = set(cab._pkg_modules())
    assert modules <= cab.ALL_CLASSIFIED
    assert modules


def test_absolute_package_import_normalizes_to_local_stem():
    from scripts import check_architecture_boundaries as cab

    assert cab._normalize_imported_name("wuwaterm.db") == "db"
    assert cab._normalize_imported_name("wuwaterm.build_pinyin") == "build_pinyin"
    assert cab._normalize_imported_name("telegram.ext") == "telegram.ext"


def test_type_checking_else_import_is_runtime(tmp_path: Path):
    from scripts import check_architecture_boundaries as cab

    source = textwrap.dedent(
        """
        from typing import TYPE_CHECKING
        if TYPE_CHECKING:
            from .models import TermEntry
        else:
            from .db import connect
        """
    )
    probe = tmp_path / "type_checking_else_probe.py"
    probe.write_text(source, encoding="utf-8")
    events = cab._iter_import_events(probe)
    by_name = {name: type_only for name, type_only, _ in events}
    assert by_name.get("models") is True
    assert by_name.get("db") is False


def test_build_pinyin_only_from_allowed_importers():
    from scripts import check_architecture_boundaries as cab

    modules = cab._pkg_modules()
    for name, path in modules.items():
        events = cab._iter_import_events(path)
        if any(imported == "build_pinyin" for imported, *_ in events):
            assert name in cab.BUILD_PINYIN_ALLOWED_IMPORTERS, name


def test_sentence_rejects_any_telegram_sdk_import(tmp_path: Path, monkeypatch):
    from scripts import check_architecture_boundaries as cab

    real_modules, collisions = cab._discover_modules()
    sample = tmp_path / "sentence.py"
    sample.write_text("import telegram\n", encoding="utf-8")
    modules = dict(real_modules)
    modules["sentence"] = sample
    monkeypatch.setattr(cab, "_discover_modules", lambda: (modules, collisions))
    assert any("Telegram SDK" in failure for failure in cab.check())


def test_check_reports_unclassified_modules(monkeypatch):
    from scripts import check_architecture_boundaries as cab

    real_modules, real_collisions = cab._discover_modules()
    fake = dict(real_modules)
    fake["rogue_helper"] = ROOT / "src" / "wuwaterm" / "lookup.py"
    monkeypatch.setattr(cab, "_discover_modules", lambda: (fake, list(real_collisions)))
    failures = cab.check()
    assert any("unclassified modules" in f and "rogue_helper" in f for f in failures)


def test_nested_package_module_and_init_are_discovered(tmp_path: Path, monkeypatch):
    """Subpackages and nested __init__.py must not escape scanning."""
    from scripts import check_architecture_boundaries as cab

    pkg = tmp_path / "wuwaterm"
    (pkg / "domain").mkdir(parents=True)
    (pkg / "lookup.py").write_text("x = 1\n", encoding="utf-8")
    (pkg / "domain" / "__init__.py").write_text("x = 1\n", encoding="utf-8")
    (pkg / "domain" / "helper.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(cab, "PACKAGE", pkg)
    modules = cab._pkg_modules()
    assert "lookup" in modules
    assert "domain" in modules
    assert modules["domain"].name == "__init__.py"
    assert "domain.helper" in modules
    failures = cab.check()
    assert any("unclassified modules" in f and "domain" in f and "domain.helper" in f for f in failures)


def test_nested_and_relative_imports_preserve_dotted_keys(tmp_path: Path, monkeypatch):
    from scripts import check_architecture_boundaries as cab

    assert cab._normalize_imported_name("wuwaterm.domain.helper") == "domain.helper"
    pkg = tmp_path / "wuwaterm"
    (pkg / "domain").mkdir(parents=True)
    (pkg / "ui").mkdir(parents=True)
    (pkg / "ui" / "helper.py").write_text("X = 1\n", encoding="utf-8")
    (pkg / "domain" / "abs_imp.py").write_text("import wuwaterm.ui.helper\n", encoding="utf-8")
    (pkg / "domain" / "rel_imp.py").write_text("from ..ui.helper import X\n", encoding="utf-8")
    (pkg / "domain" / "pkg_imp.py").write_text("from ..ui import helper\n", encoding="utf-8")
    monkeypatch.setattr(cab, "PACKAGE", pkg)

    for fname, expected in (
        ("abs_imp.py", {"ui.helper"}),
        ("rel_imp.py", {"ui", "ui.helper"}),
        ("pkg_imp.py", {"ui", "ui.helper"}),
    ):
        names = {n for n, *_ in cab._iter_import_events(pkg / "domain" / fname)}
        assert expected <= names


def test_duplicate_module_keys_fail_closed(tmp_path: Path, monkeypatch):
    from scripts import check_architecture_boundaries as cab

    pkg = tmp_path / "wuwaterm"
    (pkg / "foo").mkdir(parents=True)
    (pkg / "foo.py").write_text("x = 1\n", encoding="utf-8")
    (pkg / "foo" / "__init__.py").write_text("y = 2\n", encoding="utf-8")
    monkeypatch.setattr(cab, "PACKAGE", pkg)
    modules, collisions = cab._discover_modules()
    assert "foo" in modules
    assert any("duplicate module key 'foo'" in c for c in collisions)
    failures = cab.check()
    assert any("duplicate module key" in f for f in failures)


def test_shipped_api_package_respects_its_narrow_allowlist():
    from scripts import check_architecture_boundaries as cab

    assert cab.API_PACKAGE.is_dir()
    assert cab.check_api_package() == []


def test_api_package_may_not_reach_past_the_application_layer(tmp_path: Path, monkeypatch):
    from scripts import check_architecture_boundaries as cab

    pkg = tmp_path / "wuwaterm_api"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "routes.py").write_text(
        "from wuwaterm.application import translate_request_async\n"
        "from wuwaterm.lookup import TermService\n"
        "from wuwaterm.sentence import SentenceTranslator\n"
        "import telegram\n",
        encoding="utf-8",
    )
    (pkg / "broad.py").write_text("import wuwaterm\n", encoding="utf-8")
    (pkg / "typed.py").write_text(
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from wuwaterm.db import connect\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cab, "API_PACKAGE", pkg)
    monkeypatch.setattr(cab, "ROOT", tmp_path)

    joined = "\n".join(cab.check_api_package())
    assert "wuwaterm.lookup" in joined
    assert "wuwaterm.sentence" in joined
    assert "wuwaterm.db" in joined
    assert "Telegram SDK" in joined
    assert "not the wuwaterm package root" in joined
    assert "wuwaterm.application" not in joined


def test_shipped_scripts_report_no_import_cycles():
    from scripts import check_architecture_boundaries as cab

    assert cab.check_scripts_import_cycles() == []
    modules = cab._scripts_modules()
    edges = {name: cab._scripts_local_imports(path, modules) for name, path in modules.items()}
    assert set(cab._scripts_cycle_components(edges)) == set(cab.KNOWN_SCRIPTS_CYCLES)


def test_scripts_cycle_and_one_way_detection(tmp_path: Path, monkeypatch):
    from scripts import check_architecture_boundaries as cab

    scripts = tmp_path / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "a.py").write_text("from scripts import b\n", encoding="utf-8")
    (scripts / "b.py").write_text("import c\n", encoding="utf-8")
    (scripts / "c.py").write_text("def lazy():\n    import a\n    return a\n", encoding="utf-8")
    monkeypatch.setattr(cab, "SCRIPTS", scripts)
    monkeypatch.setattr(cab, "KNOWN_SCRIPTS_CYCLES", frozenset())

    failures = cab.check_scripts_import_cycles()
    joined = "\n".join(failures)
    assert "new import cycle among a, b, c" in joined
    assert "a -> b at scripts/a.py:1" in joined
    assert "c -> a at scripts/c.py:2" in joined

    monkeypatch.setattr(cab, "KNOWN_SCRIPTS_CYCLES", frozenset({frozenset({"a", "b", "c"})}))
    assert cab.check_scripts_import_cycles() == []

    monkeypatch.setattr(cab, "KNOWN_SCRIPTS_CYCLES", frozenset({frozenset({"one", "two"})}))
    assert any("no longer exists" in f for f in cab.check_scripts_import_cycles())

    monkeypatch.setattr(cab, "KNOWN_SCRIPTS_CYCLES", frozenset())
    monkeypatch.setattr(cab, "SCRIPTS_ONE_WAY", {"c": frozenset({"a"})})
    assert any("c must not import a" in f for f in cab.check_scripts_import_cycles())


def test_private_cross_module_import_is_rejected(tmp_path: Path, monkeypatch):
    from scripts import check_architecture_boundaries as cab

    pkg = tmp_path / "wuwaterm"
    pkg.mkdir()
    for name in cab.ALL_CLASSIFIED:
        path = pkg / f"{name.replace('.', '/')}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n", encoding="utf-8")

    (pkg / "term_matching.py").write_text(
        "def public_helper():\n    return 1\n"
        "def _private_helper():\n    return 2\n",
        encoding="utf-8",
    )
    (pkg / "term_preparation.py").write_text(
        "from .term_matching import _private_helper\n",
        encoding="utf-8",
    )
    (pkg / "sentence.py").write_text(
        "from wuwaterm.term_matching import _private_helper\n"
        "from .term_matching import public_helper as _local_alias\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(cab, "PACKAGE", pkg)
    failures = cab.check()

    assert any(
        "term_preparation.py:1: must not import private symbol '_private_helper' from term_matching" in f
        for f in failures
    ), failures
    assert any(
        "sentence.py:1: must not import private symbol '_private_helper' from term_matching" in f
        for f in failures
    ), failures
    assert not any("_local_alias" in f or "public_helper" in f for f in failures), failures


def test_pure_term_modules_do_not_reach_lookup_or_db_transitively():
    from scripts import check_architecture_boundaries as cab

    modules = cab._pkg_modules()
    graph = {
        name: {imported for imported, _, _ in cab._iter_import_events(path) if imported in modules}
        for name, path in modules.items()
    }
    externals = {
        name: {imported for imported, _, _ in cab._iter_import_events(path) if imported not in modules}
        for name, path in modules.items()
    }
    assert cab.PURE_MATCHING == {
        "attribution_candidates",
        "cjk_span",
        "document_anchor",
        "domain_knowledge",
        "english_plural",
        "fuzzy_index",
        "knowledge_probes",
        "native_gate",
        "native_kernel",
        "protected_text",
        "segmentation",
        "single_char_context",
        "skill_references",
        "structural_checks",
        "term_classification",
        "term_matching",
        "term_preparation",
        "termbase",
        "text_spans",
    }
    assert cab.PURE_MATCHING <= set(modules)
    for root in sorted(cab.PURE_MATCHING | {"translation_plan", "semantic_review_contract"}):
        seen: set[str] = {root}
        stack = [root]
        while stack:
            current = stack.pop()
            for neighbor in graph.get(current, ()):
                if neighbor not in seen:
                    seen.add(neighbor)
                    stack.append(neighbor)
        assert not (seen & cab.PURE_MATCHING_FORBIDDEN_STORAGE), (root, sorted(seen))
        for reached in seen:
            assert not any(
                ext == "sqlite3" or ext.startswith("sqlite3.")
                for ext in externals.get(reached, ())
            ), (root, reached, sorted(externals.get(reached, ())))


def test_pure_matching_module_importing_db_or_lookup_is_rejected(tmp_path: Path, monkeypatch):
    from scripts import check_architecture_boundaries as cab

    pkg = tmp_path / "wuwaterm"
    pkg.mkdir()
    for name in cab.ALL_CLASSIFIED:
        path = pkg / f"{name.replace('.', '/')}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n", encoding="utf-8")

    (pkg / "term_matching.py").write_text("from .db import connect\n", encoding="utf-8")
    (pkg / "term_preparation.py").write_text(
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from .lookup import TermService\n",
        encoding="utf-8",
    )
    (pkg / "segmentation.py").write_text("import sqlite3\n", encoding="utf-8")
    (pkg / "text_spans.py").write_text("from .review import review_pair\n", encoding="utf-8")

    monkeypatch.setattr(cab, "PACKAGE", pkg)
    joined = "\n".join(cab.check())
    assert "term_matching.py: pure matching module must not import storage" in joined
    assert "'db'" in joined
    assert "term_preparation.py: pure matching module must not import storage" in joined
    assert "'lookup'" in joined
    assert "segmentation.py: pure matching module must not import sqlite3" in joined
    assert "text_spans.py: pure matching module must not import storage" in joined
    assert "'review'" in joined


def test_shipped_deployment_admission_manifest_is_valid():
    from scripts import check_architecture_boundaries as cab

    assert cab.check_deployment_admission_manifest() == []


def _write_minimal_admission_scripts(
    tmp_path: Path,
    *,
    declared: tuple[str, ...] = ("component_runtime",),
    admission_body: str | None = None,
    extra_files: dict[str, str] | None = None,
) -> Path:
    scripts = tmp_path / "scripts"
    scripts.mkdir(parents=True)
    declared_repr = ", ".join(repr(item) for item in declared)
    (scripts / "component_runtime.py").write_text("x = 1\n", encoding="utf-8")
    (scripts / "check_architecture_boundaries.py").write_text("x = 1\n", encoding="utf-8")
    if admission_body is None:
        admission_body = textwrap.dedent(
            """\
            def _tool_modules(*names, message):
                for name in names:
                    importlib.import_module(name)
            def _tool_module(name, *, message):
                return _tool_modules(name, message=message)[0]
            def use_tools():
                return _tool_module("component_runtime", message="m")
            """
        )
    (scripts / "deployment_admission.py").write_text(
        f"import importlib\nDECLARED_DYNAMIC_TOOL_DEPS = frozenset({{{declared_repr}}})\n"
        + admission_body,
        encoding="utf-8",
    )
    if extra_files:
        for filename, content in extra_files.items():
            (scripts / filename).write_text(content, encoding="utf-8")
    return scripts


def test_admission_manifest_validation_cases(tmp_path: Path, monkeypatch):
    from scripts import check_architecture_boundaries as cab

    valid_dir = _write_minimal_admission_scripts(tmp_path / "ok")
    monkeypatch.setattr(cab, "SCRIPTS", valid_dir)
    assert cab.check_deployment_admission_manifest() == []

    undecl = _write_minimal_admission_scripts(
        tmp_path / "undeclared",
        declared=("component_runtime",),
        admission_body=(
            "def _tool_modules(*names, message):\n    for name in names:\n        importlib.import_module(name)\n"
            "def _tool_module(name, *, message):\n    return _tool_modules(name, message=message)[0]\n"
            'def use_tools():\n    _tool_module("component_runtime", message="m")\n    _tool_module("foo", message="m")\n'
        ),
        extra_files={"foo.py": "x = 1\n"},
    )
    monkeypatch.setattr(cab, "SCRIPTS", undecl)
    assert any("dynamic tool 'foo' is not listed" in f for f in cab.check_deployment_admission_manifest())

    nondisc = _write_minimal_admission_scripts(
        tmp_path / "nondisc",
        declared=("component_runtime",),
        admission_body=(
            "def _tool_modules(*names, message):\n    for name in names:\n        importlib.import_module(name)\n"
            "def _tool_module(name, *, message):\n    return _tool_modules(name, message=message)[0]\n"
            'def use_tools(dyn):\n    _tool_module("component_runtime", message="m")\n    _tool_module(dyn, message="m")\n'
        ),
    )
    monkeypatch.setattr(cab, "SCRIPTS", nondisc)
    assert any("not statically discoverable" in f for f in cab.check_deployment_admission_manifest())

    forbid = _write_minimal_admission_scripts(
        tmp_path / "forbid",
        declared=("component_runtime", "check_architecture_boundaries"),
        admission_body=(
            "def _tool_modules(*names, message):\n    for name in names:\n        importlib.import_module(name)\n"
            "def _tool_module(name, *, message):\n    return _tool_modules(name, message=message)[0]\n"
            'def use_tools():\n    return _tool_modules("component_runtime", "check_architecture_boundaries", message="m")\n'
        ),
    )
    monkeypatch.setattr(cab, "SCRIPTS", forbid)
    assert any("forbidden higher-layer dynamic tool dependency 'check_architecture_boundaries'" in f for f in cab.check_deployment_admission_manifest())

    stale = _write_minimal_admission_scripts(
        tmp_path / "stale",
        declared=("component_runtime", "stale_tool"),
        extra_files={"stale_tool.py": "x = 1\n"},
    )
    monkeypatch.setattr(cab, "SCRIPTS", stale)
    assert any("stale entry 'stale_tool'" in f for f in cab.check_deployment_admission_manifest())


@pytest.mark.parametrize(
    "alias_snippet",
    [
        'import importlib as il\ndef bypass():\n    return il.import_module("component_runtime")\n',
        'from importlib import import_module as im\ndef bypass():\n    return im("component_runtime")\n',
        'def bypass():\n    loader = importlib.import_module\n    return loader("component_runtime")\n',
    ],
)
def test_admission_manifest_rejects_import_module_aliases(
    tmp_path: Path, monkeypatch, alias_snippet: str
):
    from scripts import check_architecture_boundaries as cab

    admission_body = (
        alias_snippet
        + "def _tool_modules(*names, message):\n"
        "    for name in names:\n"
        "        importlib.import_module(name)\n"
        "def _tool_module(name, *, message):\n"
        "    return _tool_modules(name, message=message)[0]\n"
        "def use_tools():\n"
        '    return _tool_module("component_runtime", message="m")\n'
    )
    scripts = _write_minimal_admission_scripts(
        tmp_path,
        declared=("component_runtime",),
        admission_body=admission_body,
    )
    monkeypatch.setattr(cab, "SCRIPTS", scripts)
    failures = cab.check_deployment_admission_manifest()
    assert any("raw import_module call bypasses" in f for f in failures), failures


def test_entity_graph_and_domain_knowledge_layer_boundaries():
    from scripts import check_architecture_boundaries as cab

    assert "domain_knowledge" in cab.PURE_MATCHING
    assert "entity_graph" in cab.DOMAIN_CORE
    assert "entity_graph" not in cab.PURE_MATCHING
    assert "entity_graph" in cab.PURE_MATCHING_FORBIDDEN_STORAGE

    modules = cab._pkg_modules()
    eg_imports = {
        imported
        for imported, _type_only, _lineno in cab._iter_import_events(modules["entity_graph"])
        if imported in modules
    }
    assert not (eg_imports & {"knowledge_db", "sentence", "application", "translation_plan"})
