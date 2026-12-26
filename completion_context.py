"""Bounded session history and expression snippets for Winc's C# completion list."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import os
import re
from threading import Lock

from metadata import ClrTypeInfo


@dataclass
class Offer:
    version: int
    line: int
    left: str
    right: str
    prefix: str
    scope: tuple
    labels: set[str]


class SelectionHistory:
    """Winc has no accept notification. Infer multi-character completions only."""
    def __init__(self):
        self.enabled = os.environ.get("WINC_UNITY_LSP_HISTORY", "1") != "0"
        self.lock = Lock()
        self.pending: OrderedDict[str, Offer] = OrderedDict()
        self.recent: OrderedDict[tuple, str] = OrderedDict()

    def offer(self, uri, version, line, left, right, prefix, scope, items):
        if not self.enabled or not uri:
            return None
        labels = {i["label"] for i in items if i.get("kind") in (2, 3, 5, 6, 10, 20, 21)
                  and i["label"].isidentifier()}
        with self.lock:
            prev = self.pending.get(uri)
            if not prev or prev.version <= version:
                self.pending[uri] = Offer(version, line, left, right, prefix, scope, labels)
                self.pending.move_to_end(uri)
                if len(self.pending) > 16:
                    self.pending.popitem(last=False)
            return self.recent.get(scope)

    def close(self, uri):
        with self.lock:
            self.pending.pop(uri, None)

    def observe(self, uri, version, text):
        with self.lock:
            p = self.pending.get(uri)
            if not p or version <= p.version:
                return
            self.pending.pop(uri)
            lines = text.splitlines()
            if not 0 <= p.line < len(lines):
                return
            row = lines[p.line]
            if not row.startswith(p.left) or not row.endswith(p.right):
                return
            word = row[len(p.left):len(row) - len(p.right)]
            # Winc may combine confirmation and the next trigger into a single update.
            word = word.removesuffix(".")
            label = word[:-2] if word.endswith("()") else word
            chars = iter(label.lower())
            matches = all(c in chars for c in p.prefix.lower())
            if matches and label in p.labels and len(word) >= len(p.prefix) + 2:
                self.recent[p.scope] = label
                self.recent.move_to_end(p.scope)
                if len(self.recent) > 128:
                    self.recent.popitem(last=False)
            elif word.isidentifier() and word.startswith(p.prefix) and len(word) > len(p.prefix):
                # Continued local filtering of an existing list.
                p.version, p.prefix = version, word
                self.pending[uri] = p


def call_snippet(item, left, right):
    """Preserve server edits and method groups. Only expand standalone calls."""
    name = item.get("label", "")
    if (item.get("kind") not in (2, 3) or not name.isidentifier()
            or item.get("insertText", name) != name or item.get("insertTextFormat") == 2
            or item.get("textEdit") or item.get("textEditText") or item.get("command")
            or right.strip() not in ("", ";")
            or not re.fullmatch(r"\s*(?:await\s+)?(?:\w+\s*\??\.\s*)*", left)):
        return
    detail = (item.get("labelDetails") or {}).get("detail")
    item["insertText"] = name + ("()$0" if detail == "()" else "($0)")
    item["insertTextFormat"] = 2


def postfix_items(expr: str, typ: str, clr: ClrTypeInfo | None, line: int, start: int,
                  end: int, statement: bool, names: set[str]):
    """Replace the whole simple receiver chain. Keep ordinary members ahead of templates."""
    edits = []
    def add(key, snippet, hint):
        if key in names:
            return
        edits.append(dict(label=key, kind=15, filterText=key, sortText="6\t" + key,
                          detail=hint, insertTextFormat=2,
                          textEdit=dict(range=dict(start=dict(line=line, character=start),
                                                   end=dict(line=line, character=end)),
                                        newText=snippet),
                          data={"_wincUnitySynthetic": True}))

    if statement:
        add("var", "var ${1:value} = " + expr + ";$0", "Introduce local variable")
        add("log", "global::UnityEngine.Debug.Log(" + expr + ");$0", "Log to Unity Console")
        add("logwarn", "global::UnityEngine.Debug.LogWarning(" + expr + ");$0", "Unity warning")
        add("logerror", "global::UnityEngine.Debug.LogError(" + expr + ");$0", "Unity error")
        if typ in ("bool", "Boolean", "System.Boolean"):
            for key, condition in (("if", expr), ("else", "!" + expr)):
                add(key, "if (" + condition + ")\n{\n    $0\n}", "Conditional block")
            add("while", "while (" + expr + ")\n{\n    $0\n}", "While loop")
            add("do", "do\n{\n    $0\n} while (" + expr + ");", "Do-while loop")
        if typ.endswith("[]") or re.fullmatch(r"(?:System\.Collections\.Generic\.)?(?:List|HashSet|IEnumerable|IList|IReadOnlyList|Queue|Stack|Dictionary)<.+>", typ):
            add("foreach", "foreach (var ${1:item} in " + expr + ")\n{\n    $0\n}", "Iterate collection")
    if clr and clr.kind == "enum":
        for field in clr.fields.values():
            if field.visibility != "public" or field.constant is None or not field.name.isidentifier():
                continue
            value = "global::" + clr.full_name + "." + field.name
            if clr.is_flags and field.constant:
                test = f"({expr} & {value}) != 0"
                key = "has" + field.name
            else:
                test = f"{expr} == {value}"
                key = "is" + field.name
            add(key, "if (" + test + ")\n{\n    $0\n}" if statement else test + "$0", test)
    return edits
