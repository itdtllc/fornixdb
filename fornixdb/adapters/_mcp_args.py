"""What a client sent as a tool's arguments, made into what the tool takes.

Models often send the right value in the wrong form: a number as text, null
for "not given", "false" as a word, one topic where a list is asked. Those are
read as meant. Anything else is answered with a sentence naming the argument
and what it takes, before the tool runs, so nothing is half done.
"""

from __future__ import annotations

import json
import math

_WANTED = {"string": "text", "integer": "a whole number", "number": "a number",
           "boolean": "true or false", "array": "a list", "object": "an object"}
_YES, _NO = {"true", "yes", "on", "1", "1.0"}, {"false", "no", "off", "0", "0.0"}
_MAX_INT = 2 ** 63 - 1                      # what SQLite can hold


class WrongArgument(ValueError):
    pass


def too_deep(value, limit: int = 100) -> bool:
    """Nested further than any tool takes? Asked first, without recursion, so
    that no later step runs out of stack half way."""
    level = [value]
    for _ in range(limit):
        level = [x for v in level if isinstance(v, (list, dict))
                 for x in (v.values() if isinstance(v, dict) else v)]
        if not level:
            return False
    return True


def readable(value):
    """`value` with half characters (a lone surrogate, as a client that cuts
    an emoji in two sends) replaced: no file or database can hold them."""
    if isinstance(value, str):
        return value.encode("utf-8", "surrogatepass").decode("utf-8", "replace")
    if isinstance(value, list):
        return [readable(v) for v in value]
    if isinstance(value, dict):
        return {readable(k): readable(v) for k, v in value.items()}
    return value


def _number(value, whole: bool):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError
    n = value
    if isinstance(n, str):
        try:
            n = int(n)
        except ValueError:
            n = float(n)
    if isinstance(n, float):
        if not math.isfinite(n):
            raise ValueError
        if whole:
            if not n.is_integer():
                raise ValueError
            n = int(n)
    float(n)                                # OverflowError: past any number we use
    if whole and abs(n) > _MAX_INT:
        raise ValueError
    return n


def _json(text: str, kind: type):
    """`text` when it is JSON of that kind (a list sent as its own text)."""
    try:
        v = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return v if isinstance(v, kind) else None


def _one(name: str, value, schema: dict):
    kind = schema.get("type")
    try:
        if kind == "string":
            if isinstance(value, str):
                return value
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return str(value)
            raise ValueError
        if kind in ("integer", "number"):
            return _number(value, kind == "integer")
        if kind == "boolean":
            word = str(value).strip().lower()
            if word in _YES or word in _NO:
                return word in _YES
            raise ValueError
        if kind == "object":
            got = _json(value, dict) if isinstance(value, str) else value
            if not isinstance(got, dict):
                raise ValueError
            return got
        if kind == "array":
            return _many(name, value, schema.get("items") or {})
    except WrongArgument:
        raise
    except (ValueError, OverflowError):
        raise WrongArgument(f"{name} must be {_WANTED[kind]}") from None
    return value


def _many(name: str, value, item: dict) -> list:
    if isinstance(value, str):
        got = _json(value, list)
        if got is None:
            if item.get("type") == "object":
                raise ValueError
            # `topics` are single words or short names; a step may hold a comma
            got = value.split(",") if name.endswith("topics") else [value]
            got = [v.strip() for v in got if v.strip()]
        value = got
    elif isinstance(value, dict) and item.get("type") == "object":
        value = [value]
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        value = [value]
    if not isinstance(value, list):
        raise ValueError
    fields = item.get("properties")
    out = []
    for n, v in enumerate(value, 1):
        if fields is None and v is None:
            continue                        # "nothing" among words or numbers
        if fields is None:
            out.append(_one(f"{name}, entry {n},", v, item))
        elif isinstance(v, dict):
            out.append(_fields(v, fields, item.get("required", ()), f"{name}, entry {n}, "))
        else:
            out.append(v)                   # the tool says what each entry needs
    return out


def _fields(args: dict, fields: dict, needed, before: str = "") -> dict:
    out = {}
    for name, value in args.items():
        schema = fields.get(name)
        if schema is None:
            out[name] = value               # named as unknown by the caller
            continue
        if name == "max_chars" and value is None:
            out[name] = None                # no limit
            continue
        if name not in needed and (value is None or (
                value == "" and schema.get("type") not in ("string", None))):
            continue                        # "not given"
        out[name] = _one(before + name, value, schema)
    return out


def as_taken(tool: dict, args: dict) -> dict:
    """`args` in the forms `tool`'s schema names. Raises WrongArgument."""
    schema = tool["inputSchema"]
    return _fields(args, schema["properties"], schema.get("required", ()))
