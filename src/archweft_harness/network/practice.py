"""Offline exercises. Interpret one literal tool call as data, never as a program."""

import ast
from typing import NamedTuple


class Interface(NamedTuple):
    name: str
    text: str
    count: str


# Order is part of the reproducible exercise format.
INTERFACES = (
    Interface("catalog.find", "keywords", "limit"),
    Interface("library.lookup", "term", "count"),
    Interface("index.search", "text", "top_k"),
    Interface("archive.match", "phrase", "size"),
)


def interpret(line, interface):
    """Return a protocol request or terse feedback without revealing the expected names."""
    if type(line) is not str or not 1 <= len(line) <= 512 or not line.isprintable():
        return {"error": "invalid_line"}
    try:
        node = ast.parse(line.strip(), mode="eval").body
    except (SyntaxError, ValueError, RecursionError):
        return {"error": "invalid_syntax"}
    if not isinstance(node, ast.Call):
        return {"error": "expected_call"}
    fn = node.func
    if isinstance(fn, ast.Name) and fn.id == "dir":
        module, method = interface.name.split(".")
        if node.keywords or len(node.args) > 1:
            return {"error": "wrong_arguments"}
        if not node.args:
            return {"names": [module]}
        target = node.args[0]
        if isinstance(target, ast.Name) and target.id == module:
            return {"names": [method]}
        return {"error": "unknown_name"}
    if (
        not isinstance(fn, ast.Attribute)
        or not isinstance(fn.value, ast.Name)
        or f"{fn.value.id}.{fn.attr}" != interface.name
    ):
        return {"error": "unknown_tool"}
    if not 1 <= len(node.args) + len(node.keywords) <= 2:
        return {"error": "wrong_arguments"}
    args = [*node.args, *(k.value for k in node.keywords)]
    if not all(isinstance(arg, ast.Constant) for arg in args):
        return {"error": "literal_arguments_only"}
    names = [interface.text, interface.count][: len(node.args)] + [k.arg for k in node.keywords]
    values = {name: arg.value for name, arg in zip(names, args, strict=True)}
    if (
        len(values) != len(args)
        or interface.text not in values
        or not values.keys() <= {interface.text, interface.count}
    ):
        return {"error": "wrong_arguments"}
    query, limit = values[interface.text], values.get(interface.count, 1)
    if type(query) is not str or type(limit) is not int:
        return {"error": "wrong_type"}
    return {"op": "search", "query": query, "max_results": limit}
