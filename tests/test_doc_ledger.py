"""Rendering authority, recurrence and bounded document anchor projection."""

from __future__ import annotations

from wuwaterm.doc_ledger import DocumentLedger, Done
from wuwaterm.document_anchor import EstablishedRendering


def _feed(ledger, source, target, *, human, baseline, refs):
    item = Done(0, len(source), target, "human" if human else "machine", baseline, refs)
    ledger.feed(source, target, entries=[(source, item)])


def test_edit_promotes_only_the_renamed_pair_after_line_realignment() -> None:
    ledger = DocumentLedger(replay_choices=True)
    _feed(
        ledger,
        "秧秧：你好。\n星：出发。",
        "Yangyang: Hello.\nStarlight: Go.",
        human=True,
        baseline="Yangyang: Hello. Star: Go.",
        refs=(("dictionary_reference", "星", "Star"),),
    )
    # The old reference must not match inside Starlight. The unchanged
    # speaker still has machine authority even though line counts now match.
    star = EstablishedRendering("星", "Starlight", "human")
    yangyang = EstablishedRendering("秧秧", "Yangyang", "auto")
    assert ledger.project("秧秧", "") == (star, yangyang)
    assert ledger.project("秧秧", "星", used_scalars=710) == (yangyang,)
    ledger.set_explicit([("星", "Nova")])
    assert ledger.project("", "") == (EstablishedRendering("星", "Nova", "human"), yangyang)


def test_full_pool_preserves_recurring_names_when_a_human_pair_arrives() -> None:
    ledger = DocumentLedger(replay_choices=True)
    refs = tuple(("locked_term", f"名{i}", f"Name{i}") for i in range(256))
    _feed(
        ledger,
        " ".join(src for _, src, _ in refs),
        " ".join(tgt for _, _, tgt in refs),
        human=False, baseline=None, refs=refs,
    )
    _feed(ledger, "名0与新、心及新同行。", "Together.", human=False, baseline=None, refs=())
    _feed(ledger, "心：你好。", "Xin: Hello.", human=True, baseline=None, refs=())
    rows = ledger.project("名0 名1 名2", "心：你好。")
    assert rows[:3] == (
        EstablishedRendering("心", "Xin", "human"),
        EstablishedRendering("名0", "Name0", "auto"),
        EstablishedRendering("名2", "Name2", "auto"),
    )
    assert len(rows) == 12

    # Web seeds the first eligible rendering per name before harvesting.
    # With one slot reserved, 名255 never enters. 心 then evicts 名1,
    # keeping 名0 (recurring) and 名2 (lost by late insertion).
    ledger.set_explicit([("新", "Old")])
    ledger.set_explicit([("新", "Nova"), ("新", "Old")])
    rows = ledger.project("新 名0 名1 名2 名255", "心：你好。")
    assert rows[:4] == (
        EstablishedRendering("新", "Nova", "human"),
        EstablishedRendering("心", "Xin", "human"),
        EstablishedRendering("名0", "Name0", "auto"),
        EstablishedRendering("名2", "Name2", "auto"),
    )
    assert [row.source for row in rows[4:]] == [f"名{i}" for i in range(254, 246, -1)]
