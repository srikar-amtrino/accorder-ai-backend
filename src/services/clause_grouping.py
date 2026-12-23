import re
from typing import Any


def _top_level_clause_key(clause: dict) -> tuple[str, str]:
    unit_id = clause["unit_id"].strip()
    numeric_root = re.match(r"^(\d+)(?=\.|\s|\(|$)", unit_id)
    if numeric_root:
        return "unit", numeric_root.group(1).casefold()

    heading_path = clause.get("heading_path")
    if isinstance(heading_path, list) and heading_path and heading_path[0].strip():
        return "heading", heading_path[0].strip().casefold()
    return "unit", unit_id.casefold()


def _clause_depth(clause: dict) -> tuple[int, int]:
    unit_id = clause["unit_id"].strip()
    numeric_path = re.match(r"^(\d+(?:\.\d+)*)(?=\s|\(|$)", unit_id)
    unit_depth = len(numeric_path.group(1).split(".")) if numeric_path else 10**6
    heading_path = clause.get("heading_path")
    heading_depth = len(heading_path) if isinstance(heading_path, list) and heading_path else 10**6
    return unit_depth, heading_depth


def clauses_with_reference_context(clauses: list[dict]) -> list[dict]:
    grouped: dict[tuple[str, str], list[dict]] = {}
    for clause in clauses:
        grouped.setdefault(_top_level_clause_key(clause), []).append(clause)

    segments: list[dict] = []
    members_by_segment: list[list[dict]] = []
    for members in grouped.values():
        primary = min(members, key=_clause_depth)
        texts: list[str] = []
        normalized_texts: set[str] = set()
        for clause in members:
            text = clause["text"].strip()
            normalized = re.sub(r"\s+", " ", text).casefold()
            if text and normalized not in normalized_texts:
                texts.append(text)
                normalized_texts.add(normalized)
        segments.append(
            {
                "segment_id": primary["unit_id"],
                "text": "\n\n".join(texts),
                "references": [reference for clause in members for reference in clause.get("references", [])],
                "clause_type": primary.get("clause_type"),
                "sub_type": primary.get("sub_type"),
                "heading": (
                    primary.get("heading_path", [None])[0]
                    if primary.get("heading_path")
                    else primary.get("title")
                ),
            }
        )
        members_by_segment.append(members)

    aliases: dict[str, set[int]] = {}
    for index, members in enumerate(members_by_segment):
        for clause in members:
            for field in ("unit_id", "label", "article", "title"):
                value = clause.get(field)
                if isinstance(value, str) and value.strip():
                    aliases.setdefault(value.strip().casefold(), set()).add(index)

    unique_aliases = {alias: next(iter(indices)) for alias, indices in aliases.items() if len(indices) == 1}
    connected: list[dict[int, dict[str, Any]]] = [{} for _ in segments]
    for source_index, members in enumerate(members_by_segment):
        for clause in members:
            for reference in clause.get("references", []):
                target_value = reference.get("resolves_to")
                if not isinstance(target_value, str):
                    continue
                target_index = unique_aliases.get(target_value.strip().casefold())
                if target_index is None or target_index == source_index:
                    continue

                target_context = connected[source_index].setdefault(
                    target_index,
                    {"relationships": [], "references": []},
                )
                if "referenced_by_current_clause" not in target_context["relationships"]:
                    target_context["relationships"].append("referenced_by_current_clause")
                target_context["references"].append(reference)

                source_context = connected[target_index].setdefault(
                    source_index,
                    {"relationships": [], "references": []},
                )
                if "references_current_clause" not in source_context["relationships"]:
                    source_context["relationships"].append("references_current_clause")
                source_context["references"].append(reference)

    for index, segment in enumerate(segments):
        connected_clauses = []
        for related_index, relationship in sorted(connected[index].items()):
            related_segment = segments[related_index]
            connected_clause = {
                "unit_id": related_segment["segment_id"],
                "text": related_segment["text"],
                "relationships": relationship["relationships"],
                "references": relationship["references"],
            }
            for field in ("label", "article", "title"):
                value = next(
                    (
                        member[field]
                        for member in members_by_segment[related_index]
                        if isinstance(member.get(field), str)
                    ),
                    None,
                )
                if value is not None:
                    connected_clause[field] = value
            connected_clauses.append(connected_clause)
        segment["connected_clauses"] = connected_clauses
    return segments
