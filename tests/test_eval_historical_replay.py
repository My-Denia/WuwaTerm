"""The manual-only historical replay reads the real ``TranslationPlan``."""

from __future__ import annotations

from scripts import eval_historical_replay as replay
from wuwaterm.sentence import SentenceTranslator


def test_a_real_plan_freezes_and_scores(sample_db, tmp_path):
    source = "Jinhsi found an Echo."
    _exact, plan = SentenceTranslator(sample_db).plan_translation(source, to_chinese=True)
    assert plan is not None

    frozen = replay.freeze_plan(plan)
    report = replay.score_probe(
        "probe",
        frozen,
        "今汐找到了声骸。",
        replay.load_dictionary_index(sample_db),
        [],
        source_text=source,
        knowledge_db=tmp_path / "unused.db",
    )

    assert frozen["references"]
    assert report["plan"]["references"] == len(frozen["references"])
