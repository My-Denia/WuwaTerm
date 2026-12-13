"""Pin the relative-link check used by the documentation-only CI route."""

from __future__ import annotations

from scripts import check_doc_links


def _write(root, relative, text):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_repository_documentation_is_clean():
    # One scan: `main()` only wraps this same check for the CLI route, which
    # CI already runs as `scripts/check_doc_links.py`.
    assert check_doc_links.broken_links(check_doc_links.ROOT) == []


def test_missing_relative_target_is_reported(tmp_path):
    _write(tmp_path, "README.md", "readme\n")
    _write(
        tmp_path,
        "docs/guide.md",
        "[broken](../missing.md)\n"
        "[ok](../README.md)\n"
        "[anchor](#section)\n"
        "[web](https://example.invalid/page)\n"
        "[mail](mailto:someone@example.invalid)\n",
    )
    assert check_doc_links.broken_links(tmp_path) == ["docs/guide.md: ../missing.md"]


def test_fragment_only_checks_the_file(tmp_path):
    _write(tmp_path, "docs/target.md", "target\n")
    _write(tmp_path, "docs/source.md", "[ok](target.md#missing-anchor)\n")
    assert check_doc_links.broken_links(tmp_path) == []
