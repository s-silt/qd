"""Find Jinja inputs shared by the subscription editor and saved tasks."""

from jinja2 import TemplateError, meta, nodes


_LOOP_NAMES = {
    "loop_index0", "loop_index", "loop_first", "loop_last", "loop_length",
    "loop_revindex0", "loop_revindex", "loop_depth", "loop_depth0",
}


def _expressions(entry, rules, har):
    request = entry["request"]
    yield request.get("method")
    yield request.get("url")
    yield (request.get("postData") or {}).get("text") if har else request.get("data")
    for key in ("headers", "cookies"):
        for pair in request.get(key) or []:
            if not har or pair.get("checked"):
                yield pair.get("name")
                yield pair.get("value")
    for key in ("success_asserts", "failed_asserts"):
        for assertion in rules.get(key) or []:
            yield assertion.get("re")


def template_inputs(env, entries, *, har=False):
    available = set(env.globals) | _LOOP_NAMES | {"_cookies"}
    variables = set()
    defaults = {}
    for entry in entries:
        if har and not entry.get("checked"):
            continue
        rules = entry if har else entry.get("rule", {})
        for text in _expressions(entry, rules, har):
            if not isinstance(text, str) or ("{{" not in text and "{%" not in text):
                continue
            try:
                tree = env.parse(text)
                if har:
                    # Inspect untrusted subscriptions without compiling filters on page load.
                    names = {node.name for node in tree.find_all(nodes.Name) if node.ctx == "load"}
                else:
                    names = meta.find_undeclared_variables(tree)
            except (TemplateError, RecursionError):
                continue
            variables.update(names - available)
            for expr in tree.find_all(nodes.Filter):
                if expr.name != "default" or not isinstance(expr.node, nodes.Name) or not expr.args:
                    continue
                name = expr.node.name
                value = expr.args[0]
                if name in variables and isinstance(value, nodes.Const) and isinstance(value.value, (str, int, bool)):
                    defaults.setdefault(name, value.value)
        available.update(item["name"] for item in rules.get("extract_variables") or [])
    return variables, defaults
