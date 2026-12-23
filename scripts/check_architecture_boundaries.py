#!/usr/bin/env python3
"""Fail closed on forbidden import directions among shipped modules.

Intended layers (must stay aligned with docs/architecture.md):

  domain core:     attribution_candidates, corpus_retrieval, dialogue_corpus, domain_knowledge,
                   entity_graph, evidence, fuzzy_index, knowledge_db, knowledge_inspect,
                   knowledge_probes, knowledge_runtime, lookup, normalize, models, review,
                   parallel_example, cjk_span, document_anchor, doc_ledger,
                   protected_text, english_plural, segmentation,
                   semantic_review_contract, single_char_context,
                   skill_references, structural_checks, term_classification,
                   term_matching, term_preparation, termbase, text_spans,
                   entity_scope, paragraph_patch
  domain+LLM:      sentence, prompt_references, provider_capabilities,
                   translation_cache, translation_plan, llm_transport,
                   semantic_review
  application:     application (protocol-neutral API/CLI pipeline)
  shared policy:   translation_policy, constants, exclusion_metadata
  local state:     logging_utils, request_trace
  storage:         db (lazy build_pinyin only inside write helpers)
  builder:         builder, data_source, build_pinyin, knowledge_builder,
                   corpus_builder, cancellation, knowledge_archive,
                   knowledge_mining
  bootstrap:       cli, core_cli, local_data, web_component, workbench_archive
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "wuwaterm"
SCRIPTS = ROOT / "scripts"
API_PACKAGE = ROOT / "src" / "wuwaterm_api"
API_ALLOWED_WUWATERM_MODULES = frozenset(
    {"application", "local_data", "models", "translation_policy", "logging_utils", "request_trace"}
)

DOMAIN_CORE = frozenset(
    {
        "attribution_candidates",
        "corpus_retrieval",
        "dialogue_corpus",
        "domain_knowledge",
        "entity_graph",
        "evidence",
        "fuzzy_index",
        "knowledge_db",
        "knowledge_inspect",
        "knowledge_probes",
        "knowledge_runtime",
        "lookup",
        "native_kernel",
        "parallel_example",
        "normalize",
        "models",
        "name_boundary",
        "review",
        "cjk_span",
        "protected_text",
        "english_plural",
        "segmentation",
        "semantic_review_contract",
        "single_char_context",
        "skill_references",
        "structural_checks",
        "term_classification",
        "term_matching",
        "term_preparation",
        "termbase",
        "text_spans",
        "document_anchor",
        "doc_ledger",
        "entity_scope",
        "paragraph_patch",
    }
)
DOMAIN_LLM = frozenset(
    {
        "sentence",
        "prompt_references",
        "provider_capabilities",
        "translation_cache",
        "translation_plan",
        "llm_transport",
        "semantic_review",
    }
)
PURE_MATCHING = frozenset(
    {
        "attribution_candidates",
        "domain_knowledge",
        "fuzzy_index",
        "knowledge_probes",
        "name_boundary",
        "native_kernel",
        "parallel_example",
        "term_matching",
        "term_preparation",
        "cjk_span",
        "protected_text",
        "segmentation",
        "english_plural",
        "single_char_context",
        "skill_references",
        "structural_checks",
        "term_classification",
        "termbase",
        "text_spans",
        "document_anchor",
    }
)
PURE_MATCHING_FORBIDDEN_STORAGE = frozenset(
    {
        "corpus_retrieval", "db", "dialogue_corpus", "entity_graph", "knowledge_db",
        "knowledge_runtime", "lookup", "review",
    }
)
APPLICATION = frozenset({"application"})
SHARED = frozenset({"translation_policy", "constants", "exclusion_metadata"})
LOCAL_STATE = frozenset({"logging_utils", "request_trace"})
STORAGE = frozenset({"db"})
BUILDER = frozenset(
    {
        "builder",
        "data_source",
        "build_pinyin",
        "knowledge_builder",
        "corpus_builder",
        "cancellation",
        "knowledge_archive",
        "knowledge_mining",
    }
)
BOOTSTRAP = frozenset(
    {"cli", "core_cli", "local_data", "web_component", "workbench_archive"}
)

NO_BUILDER_IMPORTS = DOMAIN_CORE | DOMAIN_LLM | APPLICATION | SHARED | LOCAL_STATE
BUILD_PINYIN_ALLOWED_IMPORTERS = frozenset({"db", "builder", "build_pinyin"})
ALL_CLASSIFIED = (
    DOMAIN_CORE
    | DOMAIN_LLM
    | APPLICATION
    | SHARED
    | LOCAL_STATE
    | STORAGE
    | BUILDER
    | BOOTSTRAP
)

SCRIPTS_ONE_WAY: dict[str, frozenset[str]] = {}
KNOWN_SCRIPTS_CYCLES: frozenset[frozenset[str]] = frozenset()
ADMISSION_FORBIDDEN_DYNAMIC_TOOLS = frozenset(
    {"deployment_admission", "check_architecture_boundaries"}
)
# Same-layer edges the layer sets cannot express: the importer names a module
# that sits in its own layer, but the dependency would leak state across a
# boundary. review runs its own request-local evaluation; it must never consume
# the translation side's prepared state.
FORBIDDEN_IMPORT_EDGES: dict[str, frozenset[str]] = {
    "review": frozenset({"term_preparation"}),
}
# single_char_context is pure request-local evidence: from the package it may
# read the shared CJK span classifier and nothing else, so it cannot reach
# TranslationContext or the read-only previous segment.
SINGLE_CHAR_CONTEXT_ALLOWED_LOCAL_IMPORTS = frozenset({"cjk_span"})


def _module_key_for_path(path: Path) -> str | None:
    rel = path.relative_to(PACKAGE)
    if path.name == "__init__.py":
        return None if len(rel.parts) == 1 else ".".join(rel.parts[:-1])
    return ".".join(rel.with_suffix("").parts)


def _pkg_modules() -> dict[str, Path]:
    modules, _collisions = _discover_modules()
    return modules


def _discover_modules() -> tuple[dict[str, Path], list[str]]:
    modules: dict[str, Path] = {}
    collisions: list[str] = []
    if not PACKAGE.is_dir():
        return modules, collisions
    for path in sorted(PACKAGE.rglob("*.py")):
        key = _module_key_for_path(path)
        if key is None:
            continue
        if key in modules:
            prev = modules[key]
            try:
                prev_rel = prev.relative_to(PACKAGE).as_posix()
                path_rel = path.relative_to(PACKAGE).as_posix()
            except ValueError:
                prev_rel, path_rel = prev.as_posix(), path.as_posix()
            collisions.append(
                f"duplicate module key {key!r}: {prev_rel} and {path_rel} "
                f"(refuse silent overwrite; package initializer is what Python loads)"
            )
        modules[key] = path
    return modules, collisions


def _importer_package_parts(path: Path) -> tuple[str, ...]:
    try:
        rel = path.relative_to(PACKAGE)
    except ValueError:
        return ()
    return rel.parts[:-1] if path.name == "__init__.py" else rel.with_suffix("").parts[:-1]


def _resolve_relative_import(
    importer: Path, level: int, module: str | None, name: str | None = None
) -> str:
    pkg_parts = list(_importer_package_parts(importer))
    up = max(level - 1, 0)
    base = [] if up > len(pkg_parts) else pkg_parts[: len(pkg_parts) - up]
    if module:
        return ".".join(base + module.split(".")) if base else module
    if name:
        head = name.split(".", 1)[0]
        return ".".join(base + [head]) if base else head
    return ".".join(base)


def _append_local_events(
    events: list[tuple[str, bool, int]], key: str, type_only: bool, lineno: int
) -> None:
    if not key:
        return
    parts = key.split(".")
    for i in range(1, len(parts) + 1):
        events.append((".".join(parts[:i]), type_only, lineno))


def _is_type_checking_test(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        return any(_is_type_checking_test(value) for value in test.values)
    return False


def _normalize_imported_name(name: str) -> str:
    if name.startswith("wuwaterm."):
        return name[len("wuwaterm.") :]
    return name


def _is_telegram_sdk(name: str) -> bool:
    return name == "telegram" or name.startswith("telegram.")


def _iter_import_events(path: Path) -> list[tuple[str, bool, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    type_checking_nodes: set[ast.AST] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and _is_type_checking_test(node.test):
            for child in ast.walk(ast.Module(body=list(node.body), type_ignores=[])):
                type_checking_nodes.add(child)

    events: list[tuple[str, bool, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            type_only = node in type_checking_nodes
            if node.level:
                if module:
                    base_key = _resolve_relative_import(path, node.level, module)
                    _append_local_events(events, base_key, type_only, node.lineno)
                    for entry in node.names:
                        if entry.name != "*":
                            sub = entry.name.split(".", 1)[0]
                            sub_key = f"{base_key}.{sub}" if base_key else sub
                            _append_local_events(events, sub_key, type_only, node.lineno)
                else:
                    for entry in node.names:
                        key = _resolve_relative_import(path, node.level, None, name=entry.name)
                        _append_local_events(events, key, type_only, node.lineno)
            elif module.startswith("wuwaterm."):
                rest = module[len("wuwaterm.") :]
                _append_local_events(events, rest, type_only, node.lineno)
                for entry in node.names:
                    if entry.name != "*":
                        _append_local_events(
                            events, f"{rest}.{entry.name.split('.', 1)[0]}", type_only, node.lineno
                        )
            elif module == "wuwaterm":
                for entry in node.names:
                    _append_local_events(
                        events, entry.name.split(".", 1)[0], type_only, node.lineno
                    )
            else:
                events.append((module, type_only, node.lineno))
        elif isinstance(node, ast.Import):
            type_only = node in type_checking_nodes
            for entry in node.names:
                raw = entry.name
                name = _normalize_imported_name(raw)
                if raw == "wuwaterm" or raw.startswith("wuwaterm."):
                    _append_local_events(events, name, type_only, node.lineno)
                else:
                    events.append((name, type_only, node.lineno))
    return events


def check_api_package() -> list[str]:
    """Fail closed on anything the HTTP adapter must not reach."""
    failures: list[str] = []
    if not API_PACKAGE.is_dir():
        return failures
    for path in sorted(API_PACKAGE.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        wuwaterm_targets: list[tuple[str, int]] = []
        external_targets: list[tuple[str, int]] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and not node.level and node.module:
                module = node.module
                if module == "wuwaterm":
                    wuwaterm_targets.extend(
                        (entry.name.split(".", 1)[0], node.lineno) for entry in node.names
                    )
                elif module.startswith("wuwaterm."):
                    wuwaterm_targets.append((module[len("wuwaterm.") :].split(".", 1)[0], node.lineno))
                else:
                    external_targets.append((module, node.lineno))
            elif isinstance(node, ast.Import):
                for entry in node.names:
                    name = entry.name
                    if name == "wuwaterm":
                        wuwaterm_targets.append(("", node.lineno))
                    elif name.startswith("wuwaterm."):
                        wuwaterm_targets.append((name[len("wuwaterm.") :].split(".", 1)[0], node.lineno))
                    else:
                        external_targets.append((name, node.lineno))
        for target, lineno in wuwaterm_targets:
            if not target:
                failures.append(
                    f"{rel}:{lineno}: must import specific wuwaterm modules "
                    f"({', '.join(sorted(API_ALLOWED_WUWATERM_MODULES))}), "
                    f"not the wuwaterm package root"
                )
            elif target not in API_ALLOWED_WUWATERM_MODULES:
                failures.append(
                    f"{rel}:{lineno}: wuwaterm_api may only import "
                    f"{sorted(API_ALLOWED_WUWATERM_MODULES)} from wuwaterm; "
                    f"found wuwaterm.{target}"
                )
        for name, lineno in external_targets:
            if _is_telegram_sdk(name):
                failures.append(
                    f"{rel}:{lineno}: wuwaterm_api must not import the Telegram SDK ({name})"
                )
    return failures


def _scripts_modules() -> dict[str, Path]:
    return {path.stem: path for path in sorted(SCRIPTS.glob("*.py"))}


def _scripts_local_imports(path: Path, modules: dict[str, Path]) -> dict[str, int]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for entry in node.names:
                parts = entry.name.split(".")
                stem = parts[1] if parts[0] == "scripts" and len(parts) > 1 else parts[0]
                if stem in modules and stem != path.stem:
                    found.setdefault(stem, node.lineno)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            module = node.module or ""
            if module == "scripts":
                for entry in node.names:
                    name = entry.name.split(".")[0]
                    if name in modules and name != path.stem:
                        found.setdefault(name, node.lineno)
            else:
                stem = module.split(".")[1 if module.startswith("scripts.") else 0]
                if stem in modules and stem != path.stem:
                    found.setdefault(stem, node.lineno)
    return found


def _scripts_cycle_components(edges: dict[str, dict[str, int]]) -> list[frozenset[str]]:
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[frozenset[str]] = []
    counter = 0

    def connect(node: str) -> None:
        nonlocal counter
        index[node] = low[node] = counter
        counter += 1
        stack.append(node)
        on_stack.add(node)
        for target in sorted(edges.get(node, {})):
            if target not in index:
                connect(target)
                low[node] = min(low[node], low[target])
            elif target in on_stack:
                low[node] = min(low[node], index[target])
        if low[node] == index[node]:
            members: set[str] = set()
            while True:
                item = stack.pop()
                on_stack.discard(item)
                members.add(item)
                if item == node:
                    break
            if len(members) > 1:
                components.append(frozenset(members))

    for node in sorted(edges):
        if node not in index:
            connect(node)
    return components


def check_scripts_import_cycles() -> list[str]:
    """Fail closed on forbidden or new import cycles among deployment tools."""
    modules = _scripts_modules()
    edges = {name: _scripts_local_imports(path, modules) for name, path in modules.items()}
    failures: list[str] = []
    for importer in sorted(SCRIPTS_ONE_WAY):
        for target in sorted(SCRIPTS_ONE_WAY[importer] & set(edges.get(importer, {}))):
            failures.append(
                f"scripts/{importer}.py:{edges[importer][target]}: {importer} must not "
                f"import {target} (one-way edge: {target} imports {importer})"
            )
    cycles = _scripts_cycle_components(edges)
    for component in sorted(cycles, key=sorted):
        if component in KNOWN_SCRIPTS_CYCLES:
            continue
        inner = sorted(
            f"{name} -> {target} at scripts/{name}.py:{line}"
            for name in component
            for target, line in edges[name].items()
            if target in component
        )
        failures.append(
            "scripts: new import cycle among "
            + ", ".join(sorted(component))
            + " ("
            + "; ".join(inner)
            + ")"
        )
    for component in sorted(KNOWN_SCRIPTS_CYCLES, key=sorted):
        if component not in cycles:
            failures.append(
                "scripts: recorded import cycle among "
                + ", ".join(sorted(component))
                + " no longer exists; delete it from KNOWN_SCRIPTS_CYCLES"
            )
    return failures


def _extract_declared_tool_deps(tree: ast.Module) -> tuple[set[str] | None, list[str]]:
    rhs: ast.AST | None = None
    count = 0
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == "DECLARED_DYNAMIC_TOOL_DEPS":
                    rhs = stmt.value
                    count += 1
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id == "DECLARED_DYNAMIC_TOOL_DEPS"
            and stmt.value is not None
        ):
            rhs = stmt.value
            count += 1
    if count != 1 or rhs is None:
        return None, [
            "scripts/deployment_admission.py: must define a single top-level DECLARED_DYNAMIC_TOOL_DEPS manifest"
        ]
    inner = (
        rhs.args[0]
        if (
            isinstance(rhs, ast.Call)
            and isinstance(rhs.func, ast.Name)
            and rhs.func.id in {"frozenset", "set", "tuple", "list"}
            and len(rhs.args) == 1
            and not rhs.keywords
        )
        else rhs
    )
    if not isinstance(inner, (ast.Set, ast.Tuple, ast.List)) or not all(
        isinstance(el, ast.Constant) and isinstance(el.value, str) for el in inner.elts
    ):
        return None, [
            "scripts/deployment_admission.py: DECLARED_DYNAMIC_TOOL_DEPS must be a literal collection of strings"
        ]
    items = [el.value for el in inner.elts if isinstance(el, ast.Constant)]
    if len(items) != len(set(items)):
        return set(items), [
            "scripts/deployment_admission.py: DECLARED_DYNAMIC_TOOL_DEPS contains duplicate entries"
        ]
    return set(items), []


def check_deployment_admission_manifest() -> list[str]:
    """Verify ``DECLARED_DYNAMIC_TOOL_DEPS`` and dynamic tool calls in ``deployment_admission.py``."""
    admission_path = SCRIPTS / "deployment_admission.py"
    if not admission_path.is_file():
        return ["scripts/deployment_admission.py is missing"]

    tree = ast.parse(admission_path.read_text(encoding="utf-8"), filename=str(admission_path))
    declared, failures = _extract_declared_tool_deps(tree)

    importlib_aliases = {"importlib"}
    import_module_aliases: set[str] = set()
    discovered: list[tuple[str, int]] = []

    def walk_scope(node: ast.AST, func_name: str | None) -> None:
        if isinstance(node, ast.Import):
            for entry in node.names:
                if entry.name == "importlib" and entry.asname:
                    importlib_aliases.add(entry.asname)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "importlib":
            for entry in node.names:
                if entry.name == "*":
                    failures.append(
                        f"scripts/deployment_admission.py:{node.lineno}: wildcard 'from importlib import *' is forbidden"
                    )
                elif entry.name == "import_module":
                    import_module_aliases.add(entry.asname or "import_module")
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            val = node.value
            if (
                isinstance(val, ast.Attribute)
                and val.attr == "import_module"
                and isinstance(val.value, ast.Name)
                and val.value.id in importlib_aliases
            ):
                import_module_aliases.add(node.targets[0].id)
            elif isinstance(val, ast.Name) and val.id in importlib_aliases:
                importlib_aliases.add(node.targets[0].id)
        elif isinstance(node, ast.Call):
            is_raw_import = (
                (isinstance(node.func, ast.Name) and node.func.id in import_module_aliases)
                or (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "import_module"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in importlib_aliases
                )
            )
            if is_raw_import:
                allowed_wrapper = (
                    func_name == "_tool_modules"
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "importlib"
                    and len(node.args) == 1
                    and not node.keywords
                    and isinstance(node.args[0], ast.Name)
                    and node.args[0].id == "name"
                )
                if not allowed_wrapper:
                    failures.append(
                        f"scripts/deployment_admission.py:{node.lineno}: raw import_module call bypasses _tool_module/_tool_modules"
                    )
            elif isinstance(node.func, ast.Name) and node.func.id in {"_tool_module", "_tool_modules"}:
                is_wrapper = (
                    func_name == "_tool_module"
                    and node.func.id == "_tool_modules"
                    and len(node.args) == 1
                    and isinstance(node.args[0], ast.Name)
                    and node.args[0].id == "name"
                )
                if not is_wrapper:
                    name_exprs = list(node.args)
                    if node.func.id == "_tool_module":
                        name_exprs.extend(kw.value for kw in node.keywords if kw.arg == "name")
                    if not name_exprs:
                        failures.append(
                            f"scripts/deployment_admission.py:{node.lineno}: {node.func.id}() missing tool name argument"
                        )
                    for arg_expr in name_exprs:
                        if isinstance(arg_expr, ast.Constant) and isinstance(arg_expr.value, str):
                            discovered.append((arg_expr.value, node.lineno))
                        else:
                            failures.append(
                                f"scripts/deployment_admission.py:{node.lineno}: dynamic tool argument "
                                f"{ast.unparse(arg_expr)!r} in {node.func.id}() is not statically discoverable"
                            )
        for child in ast.iter_child_nodes(node):
            next_func = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else func_name
            walk_scope(child, next_func)

    walk_scope(tree, None)

    if declared is None:
        return failures

    discovered_lines: dict[str, list[int]] = {}
    for name, lineno in discovered:
        discovered_lines.setdefault(name, []).append(lineno)
    discovered_names = set(discovered_lines)

    for name in sorted(discovered_names - declared):
        lines = ", ".join(str(ln) for ln in sorted(set(discovered_lines[name])))
        failures.append(
            f"scripts/deployment_admission.py:{lines}: dynamic tool {name!r} "
            f"is not listed in DECLARED_DYNAMIC_TOOL_DEPS"
        )
    for name in sorted(declared - discovered_names):
        failures.append(
            f"scripts/deployment_admission.py: stale entry {name!r} in "
            f"DECLARED_DYNAMIC_TOOL_DEPS is never loaded via _tool_module/_tool_modules"
        )
    modules = _scripts_modules()
    for name in sorted(declared | discovered_names):
        if name in ADMISSION_FORBIDDEN_DYNAMIC_TOOLS:
            failures.append(
                f"scripts/deployment_admission.py: forbidden higher-layer dynamic tool dependency {name!r}"
            )
    for name in sorted(declared):
        if name not in modules:
            failures.append(
                f"scripts/deployment_admission.py: declared dynamic tool {name!r} does not exist in scripts/"
            )
    return failures


def _is_private_symbol_name(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _iter_private_cross_module_imports(path: Path) -> list[tuple[str, str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[tuple[str, str, int]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        module = node.module or ""
        if node.level:
            target = _resolve_relative_import(path, node.level, node.module) or "wuwaterm"
        elif module == "wuwaterm":
            target = "wuwaterm"
        elif module.startswith("wuwaterm."):
            target = module[len("wuwaterm.") :]
        else:
            continue
        for entry in node.names:
            symbol = entry.name.split(".", 1)[0]
            if symbol != "*" and _is_private_symbol_name(symbol):
                found.append((target, symbol, node.lineno))
    return found


def check() -> list[str]:
    modules, collisions = _discover_modules()
    failures: list[str] = list(collisions)
    failures.extend(check_api_package())
    failures.extend(check_scripts_import_cycles())
    failures.extend(check_deployment_admission_manifest())

    unclassified = sorted(set(modules) - ALL_CLASSIFIED)
    if unclassified:
        failures.append(
            "unclassified modules (add each stem to exactly one layer set): "
            + ", ".join(unclassified)
        )

    for name, path in modules.items():
        try:
            rel = path.relative_to(ROOT).as_posix()
        except ValueError:
            rel = path.as_posix()
        events = _iter_import_events(path)
        local_all = {imported for imported, _type_only, _ in events if imported in modules}
        external_all = {imported for imported, _type_only, _ in events if imported not in modules}

        sdk = sorted(n for n in external_all if _is_telegram_sdk(n))
        if sdk:
            failures.append(
                f"{rel}: must not import Telegram SDK {sdk} (TYPE_CHECKING not exempt)"
            )

        if name in DOMAIN_CORE:
            bad_llm = sorted(local_all & DOMAIN_LLM)
            if bad_llm:
                failures.append(
                    f"{rel}: domain core must not import domain+LLM {bad_llm}"
                )

        if name in PURE_MATCHING:
            bad_storage = sorted(local_all & (STORAGE | PURE_MATCHING_FORBIDDEN_STORAGE))
            if bad_storage:
                failures.append(
                    f"{rel}: pure matching module must not import storage or "
                    f"storage-coupled modules {bad_storage} (TYPE_CHECKING not exempt)"
                )
            bad_sqlite = sorted(
                ext for ext in external_all if ext == "sqlite3" or ext.startswith("sqlite3.")
            )
            if bad_sqlite:
                failures.append(
                    f"{rel}: pure matching module must not import sqlite3 "
                    f"{bad_sqlite} (TYPE_CHECKING not exempt)"
                )

        forbidden = FORBIDDEN_IMPORT_EDGES.get(name, frozenset()) & local_all
        if forbidden:
            failures.append(
                f"{rel}: must not import {sorted(forbidden)} (forbidden edge)"
            )

        if name == "single_char_context":
            unexpected = local_all - SINGLE_CHAR_CONTEXT_ALLOWED_LOCAL_IMPORTS
            if unexpected:
                failures.append(
                    f"{rel}: may only import "
                    f"{sorted(SINGLE_CHAR_CONTEXT_ALLOWED_LOCAL_IMPORTS)} from the "
                    f"package, found {sorted(unexpected)}"
                )

        if name in NO_BUILDER_IMPORTS:
            bad_builder = sorted(local_all & BUILDER)
            if bad_builder:
                failures.append(
                    f"{rel}: must not import builder-path modules {bad_builder}"
                )

        if "build_pinyin" in local_all and name not in BUILD_PINYIN_ALLOWED_IMPORTERS:
            failures.append(
                f"{rel}: only db/builder may import build_pinyin (found import of build_pinyin)"
            )

        for target, symbol, lineno in _iter_private_cross_module_imports(path):
            failures.append(
                f"{rel}:{lineno}: must not import private symbol {symbol!r} from {target}"
            )

    return failures


def main() -> int:
    if not PACKAGE.is_dir():
        print(f"missing package directory: {PACKAGE}", file=sys.stderr)
        return 2
    failures = check()
    if failures:
        print("\n".join(failures), file=sys.stderr)
        return 1
    print("architecture boundary guard ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
