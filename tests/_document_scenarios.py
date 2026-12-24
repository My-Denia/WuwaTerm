"""Replay the Web baseline's editor actions as stateless document requests."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace

from tests._document_baseline import load_text
from wuwaterm.application import _resolve_to_chinese
from wuwaterm.document_anchor import EntityProfile
from wuwaterm.document_selection import Choice, Example
from wuwaterm.document_translation import DocumentRequest, Done
from wuwaterm.segmentation import pair_segments
from wuwaterm.termbase import UserGlossaryReference
from wuwaterm.text_spans import paragraph_spans


def _examples(name: str, scenario: dict, source: str) -> tuple[Example, ...]:
    # Client-side TM hits are inputs to Core. In memory-long all three
    # paragraphs match the same example. In the short manuscript only the
    # second matches, now exactly, since lookup uses editor paragraphs.
    (entry,) = scenario["tm"]
    original, translation = entry["source_text"], entry["target_text"]
    spans = paragraph_spans(source)
    if name == "memory-short-paragraphs":
        start, end = spans[1]
        assert source[start:end] == original
        return (Example(start, end, original, translation, "normalized"),)
    assert name == "memory-long"
    return tuple(Example(a, b, original, translation, "similar") for a, b in spans)


def requests_for(
    name: str, scenario: dict, source: str, target: str, completed: list[Done]
) -> Iterator[DocumentRequest]:
    """The caller replaces completed in place with each round's resulting manuscript."""
    share = scenario.get("userReferences", False)
    direction = scenario.get("direction")
    request = DocumentRequest(
        source=source,
        to_chinese=_resolve_to_chinese(
            source, None if direction is None else direction == "zh"
        ),
        document_memory=scenario.get("precedents", True),
        include_prompt_references=scenario.get("promptReferences", True),
        include_drafts=True,
        profiles=tuple(EntityProfile(**p) for p in scenario.get("profiles", ())),
        glossary=tuple(
            UserGlossaryReference(
                **{k: v for k, v in entry.items() if k != "updated_at"}
            )
            for entry in scenario.get("termbase", ())
            if share
        ),
        examples=_examples(name, scenario, source)
        if share and scenario.get("tm")
        else (),
    )
    spans = paragraph_spans(source)
    translations = target.split("\n\n") if target else []
    history: list[Done] = []
    gaps: list[tuple[int, int]] = []
    choices: list[Choice] = []
    # A translation the user typed into the box is sent as confirmed by them.
    typed = any(step["do"] == "type-target" for step in scenario["steps"])
    origin = "human" if typed else "machine"
    for step in scenario["steps"]:
        action = step["do"]
        if action in ("paste", "manuscript", "type-target", "check", "term-run"):
            continue
        if action == "align":
            span = spans[step["source"]]
            if step["target"] is None:
                gaps.append(span)
            else:
                text = translations[step["target"]]
                history.append(Done(*span, text, origin))
        elif action in ("choose", "choose-long"):
            if request.document_memory:
                surface = step["surface"]
                start = source.index(surface, spans[step.get("segment", 0)][0])
                kind = "official_pair" if step["target"] else "not_a_term"
                choices.append(
                    Choice(start, start + len(surface), kind, step["target"])
                )
        elif action in ("translate", "replace-all"):
            yield replace(request, max_units=step.get("pauseAtRequest"))
            history = completed.copy()
        elif action == "resume":
            yield replace(request, done=tuple(history))
        elif action == "revise":
            for i, item in enumerate(history):
                if step["find"] in item.target:
                    history[i] = replace(
                        item,
                        target=item.target.replace(step["find"], step["replace"], 1),
                        origin="human",
                        baseline=item.target,
                    )
                    break
            else:
                raise AssertionError(f"{name}: missing text to revise")
        elif action == "append-source":
            start = len(source) + 2
            source += "\n\n" + load_text(step["text"])
            gaps.append((start, len(source)))
        elif action == "continue":
            if not gaps:
                # A reopened manuscript has only a translated prefix and no
                # saved offsets. Keep one Done per aligned editor paragraph.
                history = [
                    Done(*spans[i], text, origin) for i, text in enumerate(translations)
                ]
                gaps.append((spans[len(history)][0], len(source)))
            yield replace(
                request,
                source=source,
                scope=tuple(gaps),
                done=tuple(history),
                choices=tuple(choices),
            )
        elif action == "pair":
            if gaps:
                span = spans[step["index"]]
                assert span in gaps
            else:
                # The editor selects a bilingual review pair. Its cuts can
                # differ from translation units when a target exceeds 1,800.
                target = "\n\n".join(d.target for d in history)
                baseline = "\n\n".join(d.baseline or d.target for d in history)
                pairs = pair_segments(source, target)
                before = pair_segments(source, baseline)
                original = {(d.start, d.end): d for d in history}
                history = []
                for pair, old in zip(pairs, before, strict=True):
                    region = pair.source
                    if pair.index == step["index"]:
                        span = region.start, region.end
                        continue
                    text = target[pair.target.core_start : pair.target.core_end]
                    prior = baseline[old.target.core_start : old.target.core_end]
                    saved = original.get((region.start, region.end))
                    history.append(
                        Done(
                            region.start,
                            region.end,
                            text,
                            "human" if text != prior else "machine",
                            prior if text != prior else None,
                            saved.refs if saved else (),
                        )
                    )
            yield replace(
                request,
                scope=(span,),
                done=tuple(history),
                choices=tuple(choices),
                include_drafts=False,
            )
        else:
            raise AssertionError(f"{name}: unknown step {action}")
