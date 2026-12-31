"""Occurrence-level context from explicit ShowTalk records in flowState."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from typing import Any, NamedTuple

# Keep case-sensitive token boundaries so InteractTest matches but contest does not.
_TEST_STATE = re.compile(
    r"测试|(?:(?<![A-Za-z])|(?<=[a-z])(?=[A-Z]))"
    r"(?i:test|demo|gmisland|temp)"
    r"(?:(?![A-Za-z])|(?<=[a-z])(?=[A-Z]))"
)

DIALOGUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS dialogue_occurrence (
    id INTEGER PRIMARY KEY,
    text_id INTEGER NOT NULL REFERENCES parallel_text(id),
    state_key TEXT NOT NULL,
    action_pos INTEGER NOT NULL,
    item_pos INTEGER NOT NULL,
    option_pos INTEGER,
    who_id INTEGER,
    speaker_id INTEGER REFERENCES parallel_text(id),
    previous_id INTEGER REFERENCES parallel_text(id),
    following_id INTEGER REFERENCES parallel_text(id),
    prompt_id INTEGER REFERENCES parallel_text(id),
    jump_id INTEGER REFERENCES parallel_text(id)
);
CREATE INDEX IF NOT EXISTS dialogue_by_text ON dialogue_occurrence(text_id);
"""


class DialogueText(NamedTuple):
    text_key: str
    zh: str
    en: str


class DialogueContext(NamedTuple):
    state_key: str
    action_pos: int
    item_pos: int
    option_pos: int | None
    who_id: int | None
    speaker: DialogueText | None
    previous: DialogueText | None
    following: DialogueText | None
    prompt: DialogueText | None
    jump: DialogueText | None


def _key(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _jump(record: dict[str, Any], targets: dict[int, str | None]) -> str | None:
    # A compound or conditional action list is not a guaranteed transition.
    match record.get("Actions"):
        case [{"Name": "JumpTalk", "Params": {"TalkId": target}}] if type(target) is int:
            return targets.get(target)
    return None


def _show_rows(
    state: str, action_pos: int, items: list[Any]
) -> Iterator[tuple[Any, ...]]:
    targets: dict[int, str | None] = {}
    keys: list[str | None] = []
    plain: list[bool] = []
    incoming: set[int] = set()
    for item in items:
        if not isinstance(item, dict):
            keys.append(None)
            plain.append(False)
            continue
        key = _key(item.get("TidTalk"))
        keys.append(key)
        talk_id = item.get("Id")
        if type(talk_id) is int:
            targets[talk_id] = None if talk_id in targets else key
        plain.append(item.get("Type") == "Talk" and not any(
            field in item for field in (
                "Options", "Actions", "IntroActions", "OptionGroup", "TimeLimitOptionGroup"
            )
        ))
        # Even a conditional jump can make the target's predecessor ambiguous.
        stack: list[Any] = [item]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                match node:
                    case {"Name": "JumpTalk", "Params": {"TalkId": target}} if type(target) is int:
                        incoming.add(target)
                stack.extend(node.values())
            elif isinstance(node, list):
                stack.extend(node)

    def connected(left: int, right: int) -> bool:
        return (
            0 <= left < right < len(items) and plain[left] and plain[right]
            and type(items[right].get("Id")) is int
            and items[right]["Id"] not in incoming
        )

    for pos, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        key = keys[pos]
        if key:
            who = item.get("WhoId")
            if item.get("Type") != "Talk" or type(who) is not int or not 0 < who < 2**63:
                who = None
            yield (
                state, action_pos, pos, None, who, f"Speaker_{who}_Name" if who else None,
                keys[pos - 1] if connected(pos - 1, pos) else None,
                keys[pos + 1] if connected(pos, pos + 1) else None,
                None, _jump(item, targets) if "Options" not in item else None, key,
            )
        options = item.get("Options")
        if isinstance(options, list):
            for index, option in enumerate(options):
                if isinstance(option, dict) and (choice := _key(option.get("TidTalkOption"))):
                    yield (
                        state, action_pos, pos, index, None, None, None, None,
                        key, _jump(option, targets), choice,
                    )


def write_dialogue_corpus(
    conn: sqlite3.Connection,
    states: Iterable[dict[str, Any]],
    *,
    check_cancelled: Callable[[], None] | None = None,
) -> int:
    """Load flowstate rows after parallel_text in the caller's build transaction."""
    count = 0
    for row in states:
        if check_cancelled is not None:
            check_cancelled()
        if not isinstance(row, dict):
            continue
        state = _key(row.get("StateKey"))
        raw = row.get("Actions")
        if not state or _TEST_STATE.search(state) or not isinstance(raw, str) or not raw:
            continue
        actions = json.loads(raw)
        if not isinstance(actions, list):
            continue
        for pos, action in enumerate(actions):
            match action:
                case {"Name": "ShowTalk", "Params": {"TalkItems": list() as items}}:
                    cursor = conn.executemany(
                        """INSERT INTO dialogue_occurrence
                           (text_id, state_key, action_pos, item_pos, option_pos, who_id,
                            speaker_id, previous_id, following_id, prompt_id, jump_id)
                           SELECT id, ?, ?, ?, ?, ?,
                             (SELECT id FROM parallel_text WHERE text_key = ?),
                             (SELECT id FROM parallel_text WHERE text_key = ?),
                             (SELECT id FROM parallel_text WHERE text_key = ?),
                             (SELECT id FROM parallel_text WHERE text_key = ?),
                             (SELECT id FROM parallel_text WHERE text_key = ?)
                           FROM parallel_text WHERE text_key = ?""",
                        _show_rows(state, pos, items),
                    )
                    count += cursor.rowcount
    return count


def dialogue_contexts(
    conn: sqlite3.Connection, keys: Iterable[str], *, limit: int
) -> Iterator[tuple[str, DialogueContext]]:
    """Read only direct links, sharing one row budget across the input keys."""
    keys = tuple(keys)
    if not keys or len(keys) > limit:
        return
    rows = conn.execute(
        f"""SELECT t.text_key, d.state_key, d.action_pos, d.item_pos, d.option_pos, d.who_id,
                  s.text_key, s.zh, s.en, p.text_key, p.zh, p.en, n.text_key, n.zh, n.en,
                  q.text_key, q.zh, q.en, j.text_key, j.zh, j.en
           FROM parallel_text t
           CROSS JOIN dialogue_occurrence d INDEXED BY dialogue_by_text ON d.text_id = t.id
           LEFT JOIN parallel_text s ON s.id = d.speaker_id
           LEFT JOIN parallel_text p ON p.id = d.previous_id
           LEFT JOIN parallel_text n ON n.id = d.following_id
           LEFT JOIN parallel_text q ON q.id = d.prompt_id
           LEFT JOIN parallel_text j ON j.id = d.jump_id
           WHERE t.text_key IN ({','.join('?' for _ in keys)}) LIMIT ?""",
        (*keys, limit),
    )
    for row in rows:
        yield row[0], DialogueContext(
            row[1], row[2], row[3], row[4], row[5],
            *(DialogueText(*row[i:i + 3]) if row[i] is not None else None
              for i in range(6, 21, 3)),
        )
