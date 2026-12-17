"""One PR only. Cost on raw bilingual TextMap rows and a separate skill retrieval diagnostic."""

import hashlib
import math
import re
import resource
import sqlite3
import subprocess
import sys
import time
import unicodedata
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

# CPython 3.11 Linux x86_64. Only local Tokenizer.from_file is used, no Hub client.
WHEELS = """\
onnxruntime==1.24.4 --hash=sha256:e54ad52e61d2d4618dcff8fa1480ac66b24ee2eab73331322db1049f11ccf330
numpy==2.3.5 --hash=sha256:8cba086a43d54ca804ce711b2a940b16e452807acebe7852ff327f1ecd49b0d4
tokenizers==0.21.4 --hash=sha256:51b7eabb104f46c1c50b486520555715457ae833d5aee9ff6ae853d1130506ff
packaging==25.0 --hash=sha256:29572ef2b1f17581046b3a2227d5c611fb25ec70ca1ba8554b24b0e69331a484
protobuf==6.33.5 --hash=sha256:cbf16ba3350fb7b889fca858fb215967792dc125b35c7976ca4818bee3521cf0
flatbuffers==25.12.19 --hash=sha256:7634f50c427838bb021c2d66a3d1168e9d199b0607e6329399f04846d42e20b4
sympy==1.14.0 --hash=sha256:e091cc3e99d2141a0ba2847328f5479b05d94a6635cb96148ccb3f34671bd8f5
mpmath==1.3.0 --hash=sha256:a0b2b9fe80bbcd81a6647ff13108738cfb482d481d826cc0e02f5b35e5c88d2c
"""
MODEL = "https://huggingface.co/intfloat/multilingual-e5-small/resolve/614241f622f53c4eeff9890bdc4f31cfecc418b3/onnx/"
FILES = {
    "tokenizer.json": (17082730, "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39"),
    "model.onnx": (470268510, "ca456c06b3a9505ddfd9131408916dd79290368331e7d76bb621f1cba6bc8665"),
}


def report(**metrics):
    print("probe", *(f"{key}={value}" for key, value in metrics.items()), flush=True)


def prepare():
    report(wheels=1)
    Path("/tmp/wheels.txt").write_text(WHEELS)
    subprocess.run(
        ["/usr/local/bin/python", "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
         "install", "--no-cache-dir", "--no-deps", "--no-compile", "--require-hashes",
         "--index-url", "https://pypi.org/simple", "--only-binary=:all:",
         "-t", "/probe/lib", "-r", "/tmp/wheels.txt"],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for index, (name, (size, expected)) in enumerate(FILES.items(), 1):
        report(download=index)
        digest = hashlib.sha256()
        with urllib.request.urlopen(MODEL + name, timeout=45) as src, (Path("/probe") / name).open("xb") as dst:
            while chunk := src.read(1024 * 1024):
                if dst.tell() + len(chunk) > size:
                    raise ValueError
                dst.write(chunk)
                digest.update(chunk)
            if dst.tell() != size or digest.hexdigest() != expected:
                raise ValueError
    report(verified=1)


def encode(texts, prefix):
    # Bucket by input length, then restore the original order before scoring.
    order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
    vectors = np.empty((len(order), 384), dtype=np.float32)
    truncated = 0
    for offset in range(0, len(order), 16):
        batch = order[offset:offset + 16]
        items = tokenizer.encode_batch([prefix + texts[i] for i in batch])
        truncated += sum(bool(item.overflowing) for item in items)
        mask = np.array([item.attention_mask for item in items], dtype=np.int64)
        feed = dict(input_ids=np.array([item.ids for item in items], dtype=np.int64), attention_mask=mask)
        if use_types:
            feed["token_type_ids"] = np.zeros_like(mask)
        hidden, = session.run([hidden_name], feed)
        hidden[mask == 0] = 0
        pooled = hidden.sum(axis=1) / mask.sum(axis=1, keepdims=True)
        vectors[batch] = pooled / np.linalg.norm(pooled, axis=1, keepdims=True)
    if not np.isfinite(vectors).all():
        raise ValueError
    return vectors, truncated


def cost(db):
    sample = []
    rows = 0
    for key, zh, en in db.execute("SELECT text_key, zh, en FROM parallel_text ORDER BY id"):
        rows += 1
        if int(hashlib.sha256(key.encode()).hexdigest(), 16) % 100 == 0:
            sample.extend((zh, en))
            if len(sample) > 16000:
                raise ValueError
    report(corpus_rows=rows, sample_rows=len(sample) // 2)
    if not sample:
        raise ValueError
    encode(["warmup"], "passage: ")
    start = time.perf_counter()
    _, truncated = encode(sample, "passage: ")
    elapsed = time.perf_counter() - start
    report(texts=len(sample), truncated=truncated, seconds=round(elapsed, 3),
           texts_per_second=round(len(sample) / elapsed, 2),
           projected_seconds=round(2 * rows * elapsed / len(sample)),
           cost_peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


def compact(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def skills(db):
    from wuwaterm.knowledge_builder import clean_kb_text
    from wuwaterm.normalize import TAG_RE
    from wuwaterm.structural_checks import extract_placeholders

    # Count ambiguous origins before filtering out unusable owners or passages.
    rows = db.execute("""
        SELECT c.entity_id, c.context_kind, c.text_key, c.zh_text, c.en_text, p.zh, p.en,
               s.zh, s.en, r.zh, r.en,
               s.entity_type='skill' AND s.trust_tier='official_authoritative'
               AND s.source_file='BinData/skill/skill.json' AND c.source_file=s.source_file
               AND o.source_file=s.source_file AND r.entity_type='resonator'
               AND o.evidence_key=(s.entity_id || ':role:' || r.source_id)
               AND r.trust_tier='official_authoritative' AND r.source_file='BinData/role/roleinfo.json'
        FROM kb_contexts c JOIN kb_entities s ON c.entity_id=s.entity_id
        LEFT JOIN parallel_text p ON p.text_key=c.text_key
        LEFT JOIN kb_relations o ON o.src_entity_id=c.entity_id AND o.relation_type='skill_of'
        LEFT JOIN kb_entities r ON r.entity_id=o.dst_entity_id
        WHERE c.context_kind IN ('skill_resume','skill_describe')
    """).fetchall()
    counts = Counter((row[0], row[1]) for row in rows)
    keys = Counter(key for (key,) in db.execute("SELECT text_key FROM kb_contexts"))
    copies = Counter(compact(side) for row in rows for side in row[3:5])
    docs, queries = {}, {}
    for skill, kind, key, zh, en, raw_zh, raw_en, sz, se, rz, re_, official in rows:
        if not official or counts[skill, kind] != 1 or keys[key] != 1:
            continue
        if not zh or not en or (zh, en) != (clean_kb_text(raw_zh), clean_kb_text(raw_en)):
            continue
        if any(tag not in ("</color>", "</size>", "</te>") and
               not tag.startswith(("<color=", "<size=", "<te href="))
               for raw in (raw_zh, raw_en) for tag in TAG_RE.findall(raw)):
            continue
        if not re.search("[一-鿿]", zh) or not re.search("[a-zA-Z]", en):
            continue
        if any(copies[compact(t)] != 1 or extract_placeholders(t) or re.search(r"[<>{}\x00]|skill[_:]\d+", t, re.I)
               for t in (zh, en)):
            continue
        if kind == "skill_describe":
            docs[skill] = (zh, en)
        elif not any(compact(name) in compact(t)
                     for name in (sz, se, rz, re_, skill.removeprefix("skill:")) for t in (zh, en)):
            queries[skill] = (zh, en)

    pool = sorted(docs, key=lambda skill: hashlib.sha256(skill.encode()).digest())
    # One bilingual cohort. Drop either direction of containment, including a
    # summary copied verbatim into a longer paragraph, before any ranking.
    gold = [i for i, skill in enumerate(pool) if skill in queries and all(
        compact(q) not in compact(d) and compact(d) not in compact(q)
        for q, d in zip(queries[skill], docs[skill])
    )]
    report(contexts=len(rows), pool=len(pool), independent=len(gold))
    if not 6 <= len(pool) <= 1024 or not gold:
        raise ValueError
    return [docs[s] for s in pool], [queries[pool[i]] for i in gold], gold


def terms(text):
    tokens = Counter()
    for word in re.findall(r"[一-鿿]+|[a-z0-9]+", unicodedata.normalize("NFKC", text).casefold()):
        if word[0] >= "一" and len(word) > 1:
            tokens.update(word[i:i + 2] for i in range(len(word) - 1))
        else:
            tokens[word] += 1
    return tokens


def bm25(docs):
    # Positive IDF, k1=1.2, b=0.75, one vote per distinct query term.
    df = Counter(word for doc in docs for word in doc)
    avg = sum(doc.total() for doc in docs) / len(docs)
    weights = []
    for doc in docs:
        k = 1.2 * (0.25 + 0.75 * doc.total() / avg)
        weights.append({w: math.log((len(docs) + 1) / (df[w] + 0.5)) * 2.2 * tf / (tf + k)
                        for w, tf in doc.items()})
    return weights


def ranks(scores):
    # Stable ties follow pool hash order. No lexical match contributes no RRF vote.
    order = np.argsort(-scores, kind="stable")
    return np.argsort(order) + 1


def evaluate(docs, queries, gold):
    q = [[pair[lang] for pair in queries] for lang in range(2)]
    d = [[pair[lang] for pair in docs] for lang in range(2)]
    qt = [list(map(terms, side)) for side in q]
    dt = [list(map(terms, side)) for side in d]
    qv, qtr = encode(q[0] + q[1], "query: ")
    dv, dtr = encode(d[0] + d[1], "passage: ")
    report(truncated_queries=qtr, truncated_documents=dtr)
    for target, dst in enumerate(("zh", "en")):
        weights = bm25(dt[target])
        for source, src in enumerate(("zh", "en")):
            sims = np.split(qv, 2)[source] @ np.split(dv, 2)[target].T
            groups = defaultdict(list)
            for query, scores, answer in zip(qt[source], sims, gold):
                lexical = np.array([sum(doc.get(w, 0.0) for w in query) for doc in weights])
                lex, vec = ranks(lexical), ranks(scores)
                fused = ranks((lexical > 0) / (60 + lex) + 1 / (60 + vec))
                # Use source-language coverage for both targets, so the cross-
                # language control has exactly the same low/high cohorts.
                high = 2 * len(query.keys() & dt[source][answer].keys()) >= len(query)
                result = (lex[answer] if lexical[answer] > 0 else math.inf, vec[answer], fused[answer])
                groups["all"].append(result)
                groups["high" if high else "low"].append(result)
            for group in ("all", "low", "high"):
                for k in (1, 5):
                    hits = np.asarray(groups[group]).reshape(-1, 3) <= k
                    base, vector, rrf = hits.T
                    metrics = {f"{src}_{dst}_{group}_top{k}": len(hits), "bm25": int(base.sum())}
                    for name, method in (("vector", vector), ("rrf", rrf)):
                        metrics[name] = int(method.sum())
                        metrics[name + "_gain"] = int((method & ~base).sum())
                        metrics[name + "_loss"] = int((base & ~method).sum())
                        metrics[name + "_net"] = metrics[name] - metrics["bm25"]
                    report(**metrics)


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["prepare"]:
            prepare()
            sys.exit(0)
        if sys.argv[1:] != ["measure"]:
            raise ValueError
        report(loading=1)
        sys.path.insert(0, "/probe/lib")
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        db = sqlite3.connect("file:/kb?mode=ro&immutable=1", uri=True)
        metadata = dict(db.execute("SELECT key, value FROM kb_metadata"))
        if (metadata["kb_builder_version"] != "5"
                or metadata["source_commit"] != "a96f6c6e87717d528a340de37374d9fc5a5ba563"):
            raise ValueError
        tokenizer = Tokenizer.from_file("/probe/tokenizer.json")
        tokenizer.enable_truncation(max_length=512)
        tokenizer.enable_padding(pad_id=tokenizer.token_to_id("<pad>"), pad_token="<pad>")
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        session = ort.InferenceSession("/probe/model.onnx", options, providers=["CPUExecutionProvider"])
        use_types = "token_type_ids" in {item.name for item in session.get_inputs()}
        hidden_name, = [item.name for item in session.get_outputs() if len(item.shape) == 3]
        cost(db)
        evaluate(*skills(db))
        report(peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, complete=1)
    except Exception as error:
        # No exception messages, filenames, keys or text in logs.
        import traceback

        report(failed_line=next(frame.lineno for frame in reversed(traceback.extract_tb(error.__traceback__))
                                if frame.filename == __file__), status=getattr(error, "code", 0))
        sys.exit(1)
