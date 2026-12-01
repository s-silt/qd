"""Interpret prevalidated template ASTs using only the supplied symbols."""

from collections import ChainMap

from asteval import Interpreter


class TemplateInterpreter(Interpreter):
    def __init__(self, symbols):
        super().__init__(symtable=symbols, use_numpy=False, config={"import": False, "importfrom": False})
        self.symtable.pop("print", None)
        self.node_handlers["generatorexp"] = self._generator

    def _generator(self, node):
        # Evaluate the outer iterable immediately, as Python does. Iteration variables
        # belong to the generator and must not leak into the template's namespace.
        generators = node.generators
        first = self.run(generators[0].iter)
        inner = TemplateInterpreter(ChainMap({}, self.symtable))
        inner.expr = self.expr
        remaining = 100_000

        def values(level, iterable):
            nonlocal remaining
            clause = generators[level]
            for item in iterable:
                remaining -= 1
                if remaining < 0:
                    raise ValueError("Generator iteration limit exceeded")
                inner.node_assign(clause.target, item)
                if all(inner.run(test) for test in clause.ifs):
                    if level + 1 == len(generators):
                        yield inner.run(node.elt)
                    else:
                        yield from values(level + 1, inner.run(generators[level + 1].iter))

        return values(0, first)
