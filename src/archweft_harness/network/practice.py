"""Offline exercises. Interpret one literal tool call as data, never as a program."""

import ast
from typing import NamedTuple


class Interface(NamedTuple):
    name: str
    text: str
    count: str
    methods: tuple[str, str, str, str]

    def tools(self, version):
        result = {self.name.split(".")[1]: "search"}
        if version == 2:
            result.update(zip(self.methods, ("open", "find", "click", "batch_open"), strict=True))
        return result


# Order is part of the reproducible exercise format.
INTERFACES = (
    Interface("catalog.find", "keywords", "limit", ("read", "locate", "follow", "read_many")),
    Interface("library.lookup", "term", "count", ("open", "scan", "visit", "open_many")),
    Interface("index.search", "text", "top_k", ("page", "find", "click", "pages")),
    Interface("archive.match", "phrase", "size", ("fetch", "grep", "jump", "batch")),
)


def interpret(line, interface, version=1):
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
    module = interface.name.split(".")[0]
    tools = interface.tools(version)
    if isinstance(fn, ast.Name) and fn.id == "dir":
        if node.keywords or len(node.args) > 1:
            return {"error": "wrong_arguments"}
        if not node.args:
            return {"names": [module]}
        target = node.args[0]
        if isinstance(target, ast.Name) and target.id == module:
            return {"names": sorted(tools)}
        return {"error": "unknown_name"}
    if (
        not isinstance(fn, ast.Attribute)
        or not isinstance(fn.value, ast.Name)
        or fn.value.id != module
        or fn.attr not in tools
    ):
        return {"error": "unknown_tool"}
    op = tools[fn.attr]
    params = {
        "search": (interface.text, interface.count),
        "open": ("ref",),
        "find": ("ref", "text"),
        "click": ("ref", "link_id"),
        "batch_open": ("refs",),
    }[op]
    if not 1 <= len(node.args) + len(node.keywords) <= len(params):
        return {"error": "wrong_arguments"}
    args = [*node.args, *(k.value for k in node.keywords)]
    names = [*params[: len(node.args)], *(k.arg for k in node.keywords)]
    required = params[:1] if op == "search" else params
    if len(set(names)) != len(args) or not set(required) <= set(names) <= set(params):
        return {"error": "wrong_arguments"}
    if op == "batch_open":
        node = args[0]
        if not isinstance(node, ast.List) or not all(
            isinstance(x, ast.Constant) for x in node.elts
        ):
            return {"error": "literal_arguments_only"}
        if not all(type(x.value) is str for x in node.elts):
            return {"error": "wrong_type"}
        return {"op": op, "refs": [x.value for x in node.elts]}
    if not all(isinstance(arg, ast.Constant) for arg in args):
        return {"error": "literal_arguments_only"}
    values = {name: arg.value for name, arg in zip(names, args, strict=True)}
    if op != "search":
        if any(type(v) is not (int if k == "link_id" else str) for k, v in values.items()):
            return {"error": "wrong_type"}
        return {"op": op, **values}
    query, limit = values[interface.text], values.get(interface.count, 1)
    if type(query) is not str or type(limit) is not int:
        return {"error": "wrong_type"}
    return {"op": "search", "query": query, "max_results": limit}
