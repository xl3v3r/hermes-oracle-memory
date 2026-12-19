"""Read-only data for the memory view: the page of the desktop app and the
web app that draws what this store holds (desktop/plugin.js), served by
dashboard/plugin_api.py under /api/plugins/oracle/.

Three bounded reads, each one statement on a pooled connection under the
provider's search timeout:

  facts    the newest fact rows (role 'fact', without the skill-usage log)
  skills   the skills of the shared corpus, one entry a skill, and how often
           each was used
  similar  pairs of the picked facts that are close by vector distance

and one read of a single row for the detail panel. Nothing here writes.

The view shows shared memory only. Where HERMES_ORACLE_SCOPE_MODE keeps a
memory per user (auto, required) it refuses before any read: the page has no
end user to bind a scope to, and it must never show one user's rows to
another. The scope condition is in the statements all the same, so a provider
that is bound to a scope reads that scope alone.
"""

from __future__ import annotations

import re
import threading
from datetime import datetime, timezone
from typing import Any

DEFAULT_LIMIT = 300
MAX_LIMIT = 1000
SKILL_LIMIT = 500
SNIPPET_CHARS = 240
ROW_MAX_CHARS = 32000
# Two facts are drawn as related from this cosine distance down, each with at
# most this many such lines.
SIMILAR_MAX_DISTANCE = 0.35
SIMILAR_PER_NODE = 3
# A tag is drawn as a node of its own when at least two picked rows carry it;
# the most common ones first, at most this many.
TAG_NODES_MAX = 40
# Tags that say how a row is handled, not what it is about.
_HANDLING_TAGS = frozenset({"global", "pending", "wal", "session_learn"})
_HANDLING_PREFIXES = ("session:", "user:")
_GENERATED_ID_RE = re.compile(r"^(fact|chk|skill|turn|sess|mem)_[0-9a-f]{8,}", re.I)
_VIEW_SESSION = "memory-view"

SCOPED_REFUSAL = (
    "The memory view is not available here: this host keeps a memory per user "
    "(HERMES_ORACLE_SCOPE_MODE is {mode}), and the page shows shared memory only."
)


class Unavailable(Exception):
    """The view cannot be served; the message is for the page."""


# One provider for a Hermes home in this process, built on first use.
_LOCK = threading.Lock()
_PROVIDERS: dict[str, tuple[Any, Any]] = {}


def scope_refusal(plugin: Any) -> str:
    """Why the view is refused for the active profile, or ""."""
    mode = str(plugin._setting("HERMES_ORACLE_SCOPE_MODE") or "").strip().lower()
    if mode in ("", "off"):
        return ""
    return SCOPED_REFUSAL.format(mode=mode)


def provider_for(plugin: Any, home: str) -> Any:
    """The view's provider for the Hermes home *home*: built the way
    scripts/memory_cli.py builds one, once, on the pool of this process.
    Raises Unavailable with the provider's own reason when there is no pool."""
    refusal = scope_refusal(plugin)
    if refusal:
        raise Unavailable(refusal)
    with _LOCK:
        held = _PROVIDERS.get(home)
        if held and held[0] is plugin and getattr(held[1], "_pool", None):
            return held[1]
        provider = plugin.OracleMemoryProvider()
        provider.initialize(_VIEW_SESSION, hermes_home=home, platform="local")
        if not getattr(provider, "_pool", None):
            reason = str(getattr(provider, "_init_error", "") or "").strip()
            raise Unavailable(reason or "Oracle memory is not available.")
        _PROVIDERS[home] = (plugin, provider)
        return provider


def forget_providers() -> None:
    """Drop the held providers (tests)."""
    with _LOCK:
        _PROVIDERS.clear()


_ERROR_CODE_RE = re.compile(r"\b(?:ORA|DPY)-\d{3,5}\b")


def error_name(exc: BaseException) -> str:
    """An error as the page may show it: its class and its ORA- or DPY-
    codes. The driver's own message can name the connection string or the
    wallet, so it is never passed on."""
    codes = list(dict.fromkeys(_ERROR_CODE_RE.findall(str(exc))))
    return f"{type(exc).__name__}{' ' + ', '.join(codes) if codes else ''}"


def clamp_limit(value: Any, default: int = DEFAULT_LIMIT) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(1, min(MAX_LIMIT, number))


def clamp_days(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = 0
    return max(0, min(3650, number))


def _iso(value: Any) -> str:
    """A database timestamp as ISO 8601 in UTC (the database's time)."""
    if isinstance(value, datetime):
        stamp = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return ""


def _epoch(value: Any) -> int | None:
    if isinstance(value, datetime):
        stamp = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return int(stamp.timestamp())
    return None


def _fact_where(provider: Any, days: int) -> tuple[str, dict[str, Any]]:
    """The condition every fact statement shares, and its binds."""
    where = (
        "role = 'fact' AND NVL(json_value(metadata, '$.kind'), '-') <> 'skill_usage'"
    )
    binds: dict[str, Any] = {}
    scope = getattr(provider, "_scope_id", None)
    if scope is not None:
        where += " AND scope_id = :scope"
        binds["scope"] = scope
    if days:
        where += " AND created_at >= SYSTIMESTAMP - NUMTODSINTERVAL(:days, 'DAY')"
        binds["days"] = days
    return where, binds


def fact_rows(
    plugin: Any, provider: Any, *, limit: int, days: int = 0
) -> tuple[list[dict[str, Any]], int]:
    """(rows, matching): the newest *limit* fact rows, last written first,
    each with the start of its text, and how many rows match in all."""
    where, binds = _fact_where(provider, days)
    binds.update(snip=SNIPPET_CHARS, lim=limit)
    sql = f"""
        SELECT /*+ NO_PARALLEL */ memory_id, target, created_at, embedding_updated_at,
               metadata, SUBSTR(content, 1, :snip), LENGTH(content),
               CASE WHEN embedding IS NULL THEN 0 ELSE 1 END, COUNT(*) OVER ()
        FROM {provider._table}
        WHERE {where}
        ORDER BY COALESCE(embedding_updated_at, created_at) DESC, memory_id
        FETCH FIRST :lim ROWS ONLY
    """  # nosec B608 - table name validated at init; all values are bound
    rows: list[dict[str, Any]] = []
    matching = 0
    with provider._acquire_checked() as conn:
        conn.call_timeout = provider._search_ms
        with conn.cursor() as cur:
            cur.arraysize = limit + 1
            cur.prefetchrows = cur.arraysize
            plugin._execute_lobs_as_str(cur, sql, binds)
            for row in cur.fetchall():
                meta = plugin._metadata_dict(row[4])
                matching = int(row[8] or 0)
                rows.append(
                    {
                        "memory_id": provider._show_id(row[0]),
                        "target": row[1] or "memory",
                        "created": row[2],
                        "updated": row[3] or row[2],
                        "tags": [
                            t for t in (meta.get("tags") or []) if isinstance(t, str)
                        ],
                        "kind": (
                            meta.get("kind")
                            if isinstance(meta.get("kind"), str)
                            else ""
                        ),
                        "snippet": plugin._lob_text(row[5]),
                        "chars": int(row[6] or 0),
                        "embedded": bool(row[7]),
                    }
                )
    return rows, matching


def skill_rows(plugin: Any, provider: Any) -> list[dict[str, Any]]:
    """The skills of the corpus: one entry for a skill on a host, with its
    chunk count and the times of its first and last ingest. The corpus is
    shared by role, so no scope applies."""
    sql = f"""
        SELECT /*+ NO_PARALLEL */ json_value(metadata, '$.skill_name'),
               json_value(metadata, '$.host'), COUNT(*), MIN(created_at),
               MAX(COALESCE(embedding_updated_at, created_at))
        FROM {provider._table}
        WHERE role = 'skill' AND json_value(metadata, '$.skill_name') IS NOT NULL
        GROUP BY json_value(metadata, '$.skill_name'), json_value(metadata, '$.host')
        ORDER BY 5 DESC, 1
        FETCH FIRST :lim ROWS ONLY
    """  # nosec B608 - table name validated at init; all values are bound
    out: list[dict[str, Any]] = []
    with provider._acquire_checked() as conn:
        conn.call_timeout = provider._search_ms
        with conn.cursor() as cur:
            cur.arraysize = SKILL_LIMIT + 1
            cur.prefetchrows = cur.arraysize
            cur.execute(sql, {"lim": SKILL_LIMIT})
            for name, host, chunks, first, last in cur.fetchall():
                out.append(
                    {
                        "name": str(name),
                        "host": str(host or ""),
                        "chunks": int(chunks or 0),
                        "first": first,
                        "last": last,
                    }
                )
    return out


def skill_use_counts(plugin: Any, provider: Any) -> dict[str, int]:
    """How often each skill was used, from the skill-usage rows the provider
    writes where HERMES_ORACLE_CAPTURE names skill_usage. Empty where it does
    not."""
    where = "role = 'fact' AND json_value(metadata, '$.kind') = 'skill_usage'"
    binds: dict[str, Any] = {"lim": SKILL_LIMIT}
    scope = getattr(provider, "_scope_id", None)
    if scope is not None:
        where += " AND scope_id = :scope"
        binds["scope"] = scope
    sql = f"""
        SELECT /*+ NO_PARALLEL */ json_value(metadata, '$.skill'), COUNT(*)
        FROM {provider._table}
        WHERE {where}
        GROUP BY json_value(metadata, '$.skill')
        ORDER BY 2 DESC
        FETCH FIRST :lim ROWS ONLY
    """  # nosec B608 - table name validated at init; all values are bound
    with provider._acquire_checked() as conn:
        conn.call_timeout = provider._search_ms
        with conn.cursor() as cur:
            cur.execute(sql, binds)
            return {
                str(name): int(count or 0) for name, count in cur.fetchall() if name
            }


def similar_pairs(
    plugin: Any, provider: Any, *, limit: int, days: int = 0
) -> list[tuple[str, str, float]]:
    """Pairs of the newest *limit* embedded facts whose vectors are within
    SIMILAR_MAX_DISTANCE (cosine), closest first. The distances are computed
    exactly, over the picked rows only: at most limit * (limit - 1) / 2."""
    where, binds = _fact_where(provider, days)
    binds.update(lim=limit, maxd=SIMILAR_MAX_DISTANCE, pairs=limit * SIMILAR_PER_NODE)
    sql = f"""
        WITH picked AS (
            SELECT /*+ NO_PARALLEL */ memory_id, embedding
            FROM {provider._table}
            WHERE {where} AND embedding IS NOT NULL
            ORDER BY COALESCE(embedding_updated_at, created_at) DESC, memory_id
            FETCH FIRST :lim ROWS ONLY
        )
        SELECT a.memory_id, b.memory_id,
               VECTOR_DISTANCE(a.embedding, b.embedding, COSINE) AS distance
        FROM picked a JOIN picked b ON a.memory_id < b.memory_id
        WHERE VECTOR_DISTANCE(a.embedding, b.embedding, COSINE) <= :maxd
        ORDER BY distance, a.memory_id, b.memory_id
        FETCH FIRST :pairs ROWS ONLY
    """  # nosec B608 - table name validated at init; all values are bound
    with provider._acquire_checked() as conn:
        conn.call_timeout = provider._search_ms
        with conn.cursor() as cur:
            cur.arraysize = 1000
            cur.execute(sql, binds)
            return [
                (provider._show_id(a), provider._show_id(b), float(d))
                for a, b, d in cur.fetchall()
            ]


def _is_handling_tag(tag: str) -> bool:
    return tag in _HANDLING_TAGS or tag.startswith(_HANDLING_PREFIXES)


def _label(row: dict[str, Any]) -> str:
    """What a fact is called on the page: its id where a caller chose one,
    else the first line of its text."""
    mid = str(row["memory_id"])
    if not _GENERATED_ID_RE.match(mid):
        return mid
    first = (row["snippet"].strip().splitlines() or [""])[0].strip()
    return (first[:80] + "…") if len(first) > 80 else (first or mid)


def build_graph(
    facts: list[dict[str, Any]],
    matching: int,
    skills: list[dict[str, Any]],
    uses: dict[str, int],
    pairs: list[tuple[str, str, float]],
    notes: list[str] | None = None,
) -> dict[str, Any]:
    """The page's payload: nodes (memory, skill, tag), edges (tag, similar,
    skill) and the counts the page states. Pure: no database."""
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    ids = set()

    tag_count: dict[str, int] = {}
    for row in facts:
        for tag in dict.fromkeys(row["tags"]):
            if not _is_handling_tag(tag):
                tag_count[tag] = tag_count.get(tag, 0) + 1
    shown_tags = [
        tag
        for tag, count in sorted(
            tag_count.items(), key=lambda item: (-item[1], item[0])
        )
        if count >= 2
    ][:TAG_NODES_MAX]
    shown = set(shown_tags)

    by_skill: dict[str, dict[str, Any]] = {}
    for entry in skills:
        held = by_skill.setdefault(
            entry["name"],
            {"hosts": [], "chunks": 0, "first": entry["first"], "last": entry["last"]},
        )
        if entry["host"] and entry["host"] not in held["hosts"]:
            held["hosts"].append(entry["host"])
        held["chunks"] += entry["chunks"]
        first, last = _epoch(entry["first"]), _epoch(entry["last"])
        if first is not None and first < (_epoch(held["first"]) or first + 1):
            held["first"] = entry["first"]
        if last is not None and last > (_epoch(held["last"]) or last - 1):
            held["last"] = entry["last"]
    # A skill name is looked for in a fact as a whole word, and only a name
    # long enough not to be an ordinary word.
    skill_res = {
        name: re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(name)}(?![A-Za-z0-9_-])", re.I)
        for name in by_skill
        if len(name) >= 6
    }

    for row in facts:
        mid = str(row["memory_id"])
        ids.add(mid)
        tags = list(dict.fromkeys(row["tags"]))
        nodes.append(
            {
                "id": mid,
                "kind": "memory",
                "label": _label(row),
                "target": row["target"],
                "tags": tags,
                "snippet": row["snippet"],
                "chars": row["chars"],
                "embedded": row["embedded"],
                "created_at": _iso(row["created"]),
                "updated_at": _iso(row["updated"]),
                "ts": _epoch(row["created"]),
                "staging": "wal" in tags or mid.startswith("wal_"),
                "instruction": "instruction" in tags,
                "handoff": "handoff" in tags or mid.startswith("handoff:"),
            }
        )
        for tag in tags:
            if tag in shown:
                edges.append({"source": mid, "target": f"tag:{tag}", "kind": "tag"})
        text = f"{mid}\n{row['snippet']}"
        for name, pattern in skill_res.items():
            if pattern.search(text):
                edges.append(
                    {"source": mid, "target": f"skill:{name}", "kind": "skill"}
                )

    for tag in shown_tags:
        nodes.append(
            {"id": f"tag:{tag}", "kind": "tag", "label": tag, "count": tag_count[tag]}
        )
    for name, held in sorted(by_skill.items()):
        nodes.append(
            {
                "id": f"skill:{name}",
                "kind": "skill",
                "label": name,
                "hosts": sorted(held["hosts"]),
                "chunks": held["chunks"],
                "uses": int(uses.get(name, 0)),
                "created_at": _iso(held["first"]),
                "updated_at": _iso(held["last"]),
                "ts": _epoch(held["first"]),
            }
        )

    lines: dict[str, int] = {}
    similar = 0
    for a, b, distance in pairs:
        if a not in ids or b not in ids:
            continue
        if lines.get(a, 0) >= SIMILAR_PER_NODE or lines.get(b, 0) >= SIMILAR_PER_NODE:
            continue
        lines[a] = lines.get(a, 0) + 1
        lines[b] = lines.get(b, 0) + 1
        similar += 1
        edges.append(
            {
                "source": a,
                "target": b,
                "kind": "similar",
                "distance": round(distance, 4),
            }
        )

    stamps = [n["ts"] for n in nodes if n.get("ts")]
    return {
        "nodes": nodes,
        "edges": edges,
        "stats": {
            "memories": len(facts),
            "memories_matching": max(matching, len(facts)),
            "truncated": matching > len(facts),
            "skills": len(by_skill),
            "skills_used": sum(1 for name in by_skill if uses.get(name)),
            "tags": len(shown_tags),
            "similar_edges": similar,
            "not_embedded": sum(1 for row in facts if not row["embedded"]),
            "staging": sum(1 for n in nodes if n.get("staging")),
            "oldest": min(stamps) if stamps else None,
            "newest": max(stamps) if stamps else None,
        },
        "notes": list(notes or []),
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def graph(
    plugin: Any, provider: Any, *, limit: Any = None, days: Any = None
) -> dict[str, Any]:
    """The whole payload. The facts are the page: a failure there is the
    caller's to report. The skills and the similarity lines are additions: a
    failure of one is said in notes and the page is drawn without it."""
    limit, days = clamp_limit(limit), clamp_days(days)
    facts, matching = fact_rows(plugin, provider, limit=limit, days=days)
    notes: list[str] = []
    skills: list[dict[str, Any]] = []
    uses: dict[str, int] = {}
    pairs: list[tuple[str, str, float]] = []
    try:
        skills = skill_rows(plugin, provider)
        uses = skill_use_counts(plugin, provider)
    except Exception as exc:
        notes.append(f"The skill corpus was not read ({error_name(exc)}).")
    try:
        pairs = similar_pairs(plugin, provider, limit=limit, days=days)
    except Exception as exc:
        notes.append(f"Related rows were not computed ({error_name(exc)}).")
    payload = build_graph(facts, matching, skills, uses, pairs, notes)
    payload["limit"], payload["days"] = limit, days
    return payload


def row(plugin: Any, provider: Any, memory_id: Any) -> dict[str, Any] | None:
    """One fact row with its text, for the detail panel; None when there is
    no such row. Through the provider's own exact read, so its scope and its
    id rules apply."""
    if not isinstance(memory_id, str) or not memory_id.strip():
        return None
    found = provider._get_rows(memory_ids=[memory_id.strip()], limit=1)
    if not found or found[0].get("role") != "fact":
        return None
    hit = found[0]
    text = hit.get("content") or ""
    return {
        "id": hit.get("memory_id"),
        "target": hit.get("target"),
        "tags": list(hit.get("tags") or []),
        "content": text[:ROW_MAX_CHARS],
        "chars": len(text),
        "cut": len(text) > ROW_MAX_CHARS,
        "created_at": _iso(hit.get("created_at")),
        "updated_at": _iso(hit.get("updated_at")),
        "session_id": hit.get("session_id") or "",
    }
