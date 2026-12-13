"""Bounded keyword scoring and context selection for permission-filtered hits."""
import re
from unicodedata import normalize

from app.document_text import join_adjacent_chunks

TOP_K = 6
CANDIDATES_PER_CHANNEL = 18
MAX_CONTEXT_CHUNKS = 7
MAX_TERMS = 16
TOKEN = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]+")
# Count alternate textbook terms only once, regardless of the spelling in the query.
ALIASES = {"行锁": "行级锁", "表锁": "表级锁", "主键": "主码", "外键": "外码", "超键": "超码"}
FILLER = re.compile(
    r"为什么|是什么|什么是|什么时候|怎么|如何|哪些|什么|请问|请你|告诉我|解释|结合|根据|"
    r"课件|笔记|我的|资料|课程|讲讲|一下|是否|[的了吗呢与和]"
)


def keyword_weights(question: str) -> dict[str, int]:
    """Preserve identifiers such as BCNF. Chinese bigrams need no external dictionary."""
    text = FILLER.sub(" ", normalize("NFKC", question).lower())
    for term, alias in ALIASES.items():
        text = text.replace(alias, term)
    words = {}
    pairs = {}
    for token in TOKEN.findall(text):
        if token.isascii():
            if len(token) >= 2:
                words[token] = 3
        else:
            for pos in range(len(token) - 1):
                pairs[token[pos:pos + 2]] = 1
    # Avoid ranking every database course handout highly for the course name alone.
    if "数据库" in text and len(words) + len(pairs) > 2:
        pairs.pop("数据", None)
        pairs.pop("据库", None)
    # Long questions often end in a second request. Keep identifiers first, then
    # take Chinese bigrams from both ends rather than dropping the final clause.
    remaining = MAX_TERMS - len(words)
    if remaining <= 0:
        return dict(list(words.items())[:MAX_TERMS])
    if len(pairs) > remaining:
        keys = list(pairs)
        first = remaining // 2
        pairs = {k: 1 for k in keys[:first] + keys[-(remaining - first):]}
    return words | pairs


def keyword_expression(terms: dict[str, int]) -> tuple[str, list[str]]:
    # Only fixed numeric weights are interpolated. Query text travels as SQL parameters.
    clauses, params = [], []
    for term, weight in terms.items():
        variants = [term, ALIASES[term]] if term in ALIASES else [term]
        params.extend(variants)
        match = " OR ".join("LOCATE(%s, LOWER(d.content)) > 0" for _ in variants)
        clauses.append(f"CASE WHEN {match} THEN {weight} ELSE 0 END")
    return " + ".join(clauses) or "0", params


def relevance(hit: dict, total_weight: int) -> float | None:
    distance = float(hit["distance"])
    matched = int(hit["matched"])
    coverage = matched / max(1, total_weight)
    # A close paraphrase, a corroborated semantic match, or a strong literal match.
    if not (distance <= 0.40 or (matched and distance <= 0.64) or coverage >= 0.5 or matched >= 3):
        return None
    return 1 - distance + 0.55 * coverage


def fingerprints(text: str) -> set[str]:
    text = "".join(text.lower().split())
    return {text[i:i + 4] for i in range(max(1, len(text) - 3))}


def context_windows(hits: list[dict], total_weight: int) -> list[dict]:
    ranked = []
    for hit in hits:
        score = relevance(hit, total_weight)
        if score is not None:
            ranked.append((score, hit))
    ranked.sort(key=lambda item: (-item[0], item[1]["material_id"], item[1]["position"]))

    windows = []
    seen = []
    for score, hit in ranked:
        if score < ranked[0][0] * 0.60 and hit["matched"] < 3:
            continue
        center = hit["position"]
        parts = {center: hit["content"]}
        if hit["previous_content"] is not None:
            parts[center - 1] = hit["previous_content"]
        if hit["next_content"] is not None:
            parts[center + 1] = hit["next_content"]
        signature = fingerprints(hit["content"])
        if any(len(signature & old) >= 0.85 * min(len(signature), len(old)) for old in seen):
            continue

        # A new window can bridge two earlier windows. Merge transitively, preserving
        # the highest-ranked center and never attaching text from another document.
        same = [w for w in windows if w["material_id"] == hit["material_id"]]
        touching = [w for w in same if min(w["parts"]) <= max(parts) + 1 and max(w["parts"]) >= min(parts) - 1]
        if touching:
            merged = parts.copy()
            for window in touching:
                merged.update(window["parts"])
            if len(merged) <= MAX_CONTEXT_CHUNKS:
                touching[0]["parts"] = merged
                for window in touching[1:]:
                    windows.remove(window)
                seen.append(signature)
            continue
        if len(same) < 3:
            windows.append({**hit, "parts": parts})
            seen.append(signature)
    return windows


def select_sources(hits: list[dict], total_weight: int) -> list[dict]:
    windows = context_windows(hits, total_weight)
    # Reserve a place for each relevant scope before filling the remaining slots.
    first = {}
    for window in windows:
        first.setdefault(window["visibility"], window)
    chosen = list(first.values())
    chosen.extend(w for w in windows if w is not first[w["visibility"]])
    sources = []
    sent = set()
    for window in chosen:
        parts = window.pop("parts")
        excerpt = join_adjacent_chunks([parts[i] for i in sorted(parts)])
        # Different chunk boundaries can yield nearly identical passages in repeated slides.
        signature = fingerprints(excerpt)
        if len(signature & sent) >= 0.60 * len(signature):
            continue
        sent.update(signature)
        sources.append({**window, "context_start": min(parts), "context_end": max(parts), "excerpt": excerpt})
        if len(sources) == TOP_K:
            break
    return sources
