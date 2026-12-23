import json
from typing import Any


def escape_inner_quotes(malformed: str) -> str:
    """Escape unescaped double quotes inside JSON string values."""

    out: list[str] = []
    in_string = False
    i = 0
    while i < len(malformed):
        char = malformed[i]
        if not in_string:
            if char == '"':
                in_string = True
            out.append(char)
        elif char == "\\":
            out.append(malformed[i : i + 2])
            i += 2
            continue
        elif char == '"':
            tail = malformed[i + 1 :].lstrip()
            if not tail or tail[0] in ",:]}":
                in_string = False
                out.append(char)
            else:
                out.append('\\"')
        else:
            out.append(char)
        i += 1
    return "".join(out)


def loads_with_quote_repair(value: str) -> Any:
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return json.loads(escape_inner_quotes(value))
