"""The Terraform edits the AI may make. Everything else is refused.

The guard compares a stack's code before and after an edit and accepts it only if it is
one of the edits in the catalogue below, and that edit is switched on in config.yaml
(`terraform_edits`):

  resize                    the resource's own size attribute, set to a plain value
  delete                    the resource's block, or its entry in its for_each map, removed
  snapshot_before_delete    `final_snapshot` switched on for one volume
  narrow_iam                a policy's statements replaced by literal ones that grant less
  s3_lifecycle_transitions  one new lifecycle configuration: transitions, plus the cleanup of
                            unfinished uploads that checkov requires. Nothing that deletes objects

It reads the code's structure (a small HCL reader is included), not a diff. Outside the
edited resource every byte must be the same. Whatever it can't read, or can't show to be
allowed, is refused, so a refusal means "a person has to make this change", not "this is bad".

Comments are free inside the edited spot, except lines that steer a scanner (checkov, tflint...).

Standard library only, and no imports from this project: CI loads this file on its own,
from the base branch (ci/edit_guard_pr.py).
"""

from __future__ import annotations

import posixpath
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, NoReturn

# --------------------------------------------------------------------------- #
# The catalogue: what config.yaml can choose from
# --------------------------------------------------------------------------- #

# resource type -> size attribute -> (kind of literal, pattern its text must match)
RESIZE = {
    "aws_instance": {"instance_type": ("string", r"[a-z0-9-]+\.[a-z0-9-]+")},
    "aws_lambda_function": {"memory_size": ("number", r"[1-9][0-9]{2,4}")},
    "aws_db_instance": {"instance_class": ("string", r"db\.[a-z0-9-]+\.[a-z0-9-]+")},
}
DELETE = ("aws_ebs_volume", "aws_instance")
SNAPSHOT_TYPE = "aws_ebs_volume"
NARROW_IAM = ("aws_iam_role_policy", "aws_iam_policy")
LIFECYCLE_TYPE = "aws_s3_bucket_lifecycle_configuration"
ABORT_BLOCK = "abort_incomplete_multipart_upload"
MIN_ABORT_DAYS = 7
STORAGE_CLASSES = ("STANDARD_IA", "ONEZONE_IA", "INTELLIGENT_TIERING", "GLACIER_IR", "GLACIER", "DEEP_ARCHIVE")

# A proposal's change_kind -> the edits that can carry it out. `stop` and `other` have none.
KIND_EDITS = {
    "resize_down": ("resize",),
    "resize_up": ("resize",),
    "delete": ("delete", "snapshot_before_delete"),
    "narrow_permissions": ("narrow_iam",),
    "storage_class": ("s3_lifecycle_transitions",),
}
EDITS = ("resize", "delete", "snapshot_before_delete", "narrow_iam", "s3_lifecycle_transitions")


def check_allowed(allowed: Any) -> dict:
    """Validate a `terraform_edits` section against the catalogue.

    Args:
        allowed: The section as read from YAML.

    Returns:
        A plain dict with every edit present; an edit that was left out is off.

    Raises:
        ValueError: If the section is missing or names something the catalogue doesn't have.
    """
    if not isinstance(allowed, dict):
        raise ValueError("terraform_edits is missing: list the Terraform edits the AI may make "
                         "(terraform_edits: {} allows none)")
    unknown = sorted(str(k) for k in allowed if k not in EDITS)
    if unknown:
        raise ValueError(f"terraform_edits: unknown edit {', '.join(unknown)}; choose from {', '.join(EDITS)}")
    out: dict[str, Any] = {}

    resize = allowed.get("resize", {})
    if not isinstance(resize, dict):
        raise ValueError("terraform_edits.resize must map a resource type to its size attribute")
    for rtype, attr in resize.items():
        if rtype not in RESIZE:
            raise ValueError(f"terraform_edits.resize: unknown resource type {rtype!r}; choose from {', '.join(RESIZE)}")
        if not isinstance(attr, str) or attr not in RESIZE[rtype]:
            raise ValueError(f"terraform_edits.resize.{rtype}: unknown attribute {attr!r}; "
                             f"choose from {', '.join(RESIZE[rtype])}")
    out["resize"] = dict(resize)

    for name, known in (("delete", DELETE), ("narrow_iam", NARROW_IAM)):
        types = allowed.get(name, [])
        if not isinstance(types, list):
            raise ValueError(f"terraform_edits.{name} must be a list of resource types")
        for t in types:
            if t not in known:
                raise ValueError(f"terraform_edits.{name}: unknown resource type {t!r}; choose from {', '.join(known)}")
        out[name] = list(types)

    for name in ("snapshot_before_delete", "s3_lifecycle_transitions"):
        value = allowed.get(name, False)
        if not isinstance(value, bool):
            raise ValueError(f"terraform_edits.{name} must be true or false")
        out[name] = value
    return out


def kind_supported(change_kind: str | None, allowed: dict) -> bool:
    """Can any allowed edit carry out this kind of change?

    Args:
        change_kind: The proposal's change_kind.
        allowed: The allowed edits, from check_allowed.

    Returns:
        False if the change always needs a person.
    """
    return any(allowed.get(e) for e in KIND_EDITS.get(change_kind or "", ()))


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str = ""  # why it was refused
    edit: str = ""    # which catalogue edit it is
    action: str = ""  # what the plan must show for the address: create, update or delete


class _Refused(Exception):
    pass


def _refuse(reason: str) -> NoReturn:
    """Stop the check with a reason.

    Args:
        reason: Why the edit is refused.

    Raises:
        _Refused: Always.
    """
    raise _Refused(reason)


# --------------------------------------------------------------------------- #
# Reading HCL: tokens
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Tok:
    kind: str   # ident | number | string | heredoc | op | newline | comment
    text: str
    start: int
    end: int
    plain: bool = True  # strings: no ${}, no %{} and no backslash, so the text is the value


_IDENT = re.compile(r"[^\W\d][\w-]*")
_NUMBER = re.compile(r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?(?!\w)")
_OP = re.compile(r"\.\.\.|==|!=|<=|>=|&&|\|\||=>|::|[-+*/%!<>?:=.,()\[\]{}]")
_HEREDOC = re.compile(r"<<-?([^\W\d][\w-]*)\n")
_CLOSERS = {"(": ")", "[": "]", "{": "}"}


def _line(text: str, pos: int) -> int:
    """Line number of a position, for messages.

    Args:
        text: The file.
        pos: Offset in it.

    Returns:
        The 1-based line number.
    """
    return text.count("\n", 0, pos) + 1


def _template_at(text: str, i: int) -> str | None:
    """What a `$` or `%` at this position starts.

    Args:
        text: The file.
        i: Offset of the character.

    Returns:
        "open" for `${` / `%{`, "escaped" for `$${` / `%%{`, None for a plain character.
    """
    c = text[i]
    if text.startswith(c * 3 + "{", i):
        _refuse(f"line {_line(text, i)}: can't read {c * 3}{{")
    if text.startswith(c * 2 + "{", i):
        return "escaped"
    return "open" if text.startswith(c + "{", i) else None


def _skip_string(text: str, i: int, comments: list[Tok]) -> tuple[int, bool]:
    """Find the end of a quoted string.

    Args:
        text: The file.
        i: Offset of the opening quote.
        comments: Collects comments found inside interpolations.

    Returns:
        (offset after the closing quote, whether the string is plain).
    """
    j, plain = i + 1, True
    while j < len(text):
        c = text[j]
        if c == '"':
            return j + 1, plain
        if c == "\n":
            break
        if c == "\\":
            plain = False
            if text[j + 1:j + 2] == "\n":
                break
            j += 2
            continue
        kind = _template_at(text, j) if c in "$%" else None
        if kind:
            plain = False
            j = j + 3 if kind == "escaped" else _lex(text, j + 2, True, comments)[1]
            continue
        j += 1
    _refuse(f"line {_line(text, i)}: unterminated string")


def _skip_heredoc(text: str, i: int, marker: str, body: int, comments: list[Tok]) -> int:
    """Find the end of a heredoc.

    Args:
        text: The file.
        i: Offset of the `<<`.
        marker: The end marker.
        body: Offset of the first body line.
        comments: Collects comments found inside interpolations.

    Returns:
        Offset after the closing marker (before its newline).
    """
    j, line_start = body, True
    while j < len(text):
        if line_start:
            eol = text.find("\n", j)
            eol = len(text) if eol < 0 else eol
            if text[j:eol].strip() == marker:
                return eol
            line_start = False
            continue
        c = text[j]
        kind = _template_at(text, j) if c in "$%" else None
        if kind:
            j = j + 3 if kind == "escaped" else _lex(text, j + 2, True, comments)[1]
            continue
        line_start = c == "\n"
        j += 1
    _refuse(f"line {_line(text, i)}: unterminated heredoc")


def _lex(text: str, i: int, in_template: bool, comments: list[Tok]) -> tuple[list[Tok], int]:
    """Split HCL into tokens.

    Args:
        text: The file.
        i: Where to start.
        in_template: Stop after the `}` that closes an interpolation, instead of at the end.
        comments: Collects every comment, including the ones inside interpolations.

    Returns:
        (tokens, offset where reading stopped).
    """
    toks: list[Tok] = []
    depth = 0

    def add(kind: str, end: int, plain: bool = True) -> int:
        """Record a token that starts at the current position.

        Args:
            kind: Token kind.
            end: Offset after it.
            plain: For strings, whether the text is the value.

        Returns:
            The offset after the token.
        """
        toks.append(Tok(kind, text[i:end], i, end, plain))
        if kind == "comment":
            comments.append(toks[-1])
        return end

    while i < len(text):
        c = text[i]
        if c in " \t":
            i += 1
        elif c == "\n":
            i = add("newline", i + 1)
        elif c == "#" or text.startswith("//", i):
            eol = text.find("\n", i)
            i = add("comment", len(text) if eol < 0 else eol)
        elif text.startswith("/*", i):
            close = text.find("*/", i + 2)
            if close < 0:
                _refuse(f"line {_line(text, i)}: unterminated comment")
            i = add("comment", close + 2)
        elif c == '"':
            end, plain = _skip_string(text, i, comments)
            i = add("string", end, plain)
        elif m := _HEREDOC.match(text, i):
            i = add("heredoc", _skip_heredoc(text, i, m.group(1), m.end(), comments), False)
        elif m := _IDENT.match(text, i):
            i = add("ident", m.end())
        elif m := _NUMBER.match(text, i):
            i = add("number", m.end())
        elif in_template and c == "~":  # whitespace trimming: ${~ x ~}
            i += 1
        elif m := _OP.match(text, i):
            if in_template and c == "{":
                depth += 1
            elif in_template and c == "}":
                if depth == 0:
                    return toks, i + 1
                depth -= 1
            i = add("op", m.end())
        else:
            _refuse(f"line {_line(text, i)}: can't read {c!r}")
    if in_template:
        _refuse("unterminated ${ or %{")
    return toks, i


# --------------------------------------------------------------------------- #
# Reading HCL: blocks and attributes
# --------------------------------------------------------------------------- #

@dataclass
class Attr:
    name: str
    start: int
    end: int
    value: list[Tok]  # without comments

    @property
    def span(self) -> tuple[int, int]:
        """Where the value is in the file.

        Returns:
            (start, end) offsets.
        """
        return self.value[0].start, self.value[-1].end


@dataclass
class Block:
    type: str
    labels: list[str]
    start: int
    end: int = 0
    items: list["Attr | Block"] = field(default_factory=list)

    def attr(self, name: str) -> Attr | None:
        """Look up an attribute of this block.

        Args:
            name: Attribute name.

        Returns:
            The attribute, or None.
        """
        return next((x for x in self.items if isinstance(x, Attr) and x.name == name), None)

    def blocks(self, type_: str) -> list["Block"]:
        """Look up nested blocks.

        Args:
            type_: Block type.

        Returns:
            The nested blocks of that type.
        """
        return [x for x in self.items if isinstance(x, Block) and x.type == type_]


@dataclass
class File:
    path: str
    text: str
    toks: list[Tok]
    comments: list[Tok]
    items: list[Block]


def _is(t: Tok | None, text: str) -> bool:
    """Is this token the given operator?

    Args:
        t: The token, or None at the end.
        text: The operator.

    Returns:
        True if it is.
    """
    return t is not None and t.kind == "op" and t.text == text


class _Parser:
    """Turns tokens (comments removed) into blocks and attributes."""

    def __init__(self, path: str, toks: list[Tok]):
        """Prepare to parse one file.

        Args:
            path: File path, for messages.
            toks: Its tokens, without comments.
        """
        self.path, self.toks, self.i = path, toks, 0

    def peek(self) -> Tok | None:
        """The next token.

        Returns:
            The token, or None at the end of the file.
        """
        return self.toks[self.i] if self.i < len(self.toks) else None

    def body(self, nested: bool) -> list[Attr | Block]:
        """Parse attributes and blocks up to the closing brace or the end of the file.

        Args:
            nested: Whether a closing brace must end this body.

        Returns:
            The items, in order.
        """
        items: list[Attr | Block] = []
        while True:
            t = self.peek()
            if t is None:
                if nested:
                    _refuse(f"{self.path}: a block is never closed")
                return items
            if t.kind == "newline":
                self.i += 1
                continue
            if _is(t, "}") and nested:
                return items  # the caller consumes the brace
            if t.kind != "ident":
                _refuse(f"{self.path}: can't read the code at {t.text[:30]!r}")
            self.i += 1
            items.append(self.attr(t) if _is(self.peek(), "=") else self.block(t))
            names = [x.name for x in items if isinstance(x, Attr)]
            if len(names) != len(set(names)):
                _refuse(f"{self.path}: {t.text} is set twice in one block")
            t = self.peek()
            if t is not None and t.kind != "newline" and not (nested and _is(t, "}")):
                _refuse(f"{self.path}: can't read the code at {t.text[:30]!r}")

    def attr(self, name: Tok) -> Attr:
        """Parse `name = value`; the value ends at a newline outside brackets.

        Args:
            name: The name token (already consumed).

        Returns:
            The attribute.
        """
        self.i += 1  # the "="
        value: list[Tok] = []
        stack: list[str] = []
        while (t := self.peek()) is not None:
            if not stack and (t.kind == "newline" or _is(t, "}")):
                break
            if t.kind == "op" and t.text in _CLOSERS:
                stack.append(_CLOSERS[t.text])
            elif t.kind == "op" and t.text in _CLOSERS.values():
                if not stack or stack.pop() != t.text:
                    _refuse(f"{self.path}: brackets don't match in {name.text}")
            value.append(t)
            self.i += 1
        if stack or not value:
            _refuse(f"{self.path}: can't read the value of {name.text}")
        return Attr(name.text, name.start, value[-1].end, value)

    def block(self, type_: Tok) -> Block:
        """Parse `type "label" ... { body }`.

        Args:
            type_: The type token (already consumed).

        Returns:
            The block.
        """
        b = Block(type_.text, [], type_.start)
        while (t := self.peek()) is not None and not _is(t, "{"):
            if t.kind == "ident":
                b.labels.append(t.text)
            elif t.kind == "string" and t.plain:
                b.labels.append(t.text[1:-1])
            else:
                _refuse(f"{self.path}: can't read the code at {t.text[:30]!r}")
            self.i += 1
        if t is None:
            _refuse(f"{self.path}: can't read the code at the end of the file")
        self.i += 1
        b.items = self.body(nested=True)
        b.end = self.toks[self.i].end
        self.i += 1
        return b


def _read(path: str, text: str) -> File:
    """Parse one .tf file.

    Args:
        path: Its path.
        text: Its content.

    Returns:
        The parsed file.
    """
    for i, c in enumerate(text):
        # Also refuses \r, other control characters, and invisible or direction-changing Unicode.
        if c not in "\n\t" and not c.isprintable():
            _refuse(f"{path} line {_line(text, i)}: unexpected character {c!r}")
    comments: list[Tok] = []
    toks, _ = _lex(text, 0, False, comments)
    items = _Parser(path, [t for t in toks if t.kind != "comment"]).body(nested=False)
    if stray := next((x for x in items if isinstance(x, Attr)), None):
        _refuse(f"{path}: {stray.name} is outside any block")
    return File(path, text, toks, comments, items)


def _sig(toks: list[Tok]) -> list[tuple[str, str]]:
    """Tokens without their positions, so code can be compared while ignoring spacing.

    Args:
        toks: Tokens.

    Returns:
        (kind, text) pairs, with repeated newlines collapsed and none at either end.
    """
    out: list[tuple[str, str]] = []
    for t in toks:
        if t.kind == "newline" and (not out or out[-1][0] == "newline"):
            continue
        out.append((t.kind, t.text))
    if out and out[-1][0] == "newline":
        out.pop()
    return out


def _item_sig(item: Attr | Block) -> tuple:
    """A comparable form of an attribute or block, ignoring spacing and comments.

    Args:
        item: The attribute or block.

    Returns:
        A nested tuple.
    """
    if isinstance(item, Attr):
        return "attr", item.name, tuple(_sig(item.value))
    return "block", item.type, tuple(item.labels), tuple(_item_sig(x) for x in item.items)


@dataclass
class Entry:
    key: str
    start: int
    end: int
    value: list[Tok]


def _object(toks: list[Tok], what: str) -> list[Entry]:
    """Split an object literal `{ key = value, ... }` into its entries.

    Args:
        toks: The object's tokens, braces included, without comments.
        what: What it is, for messages.

    Returns:
        The entries, in order.
    """
    if len(toks) < 2 or not _is(toks[0], "{") or not _is(toks[-1], "}"):
        _refuse(f"{what} isn't a literal {{ ... }} map")
    entries: list[Entry] = []
    i, last = 1, len(toks) - 1
    while i < last:
        t = toks[i]
        if t.kind == "newline":
            i += 1
            continue
        if not (t.kind == "ident" or (t.kind == "string" and t.plain)) or not (
                _is(toks[i + 1], "=") or _is(toks[i + 1], ":")):
            _refuse(f"{what}: can't read the map at {t.text[:30]!r}")
        value, i = _until_separator(toks, i + 2, last, newline_ends=True)
        if not value:
            _refuse(f"{what}: {t.text} has no value")
        entries.append(Entry(t.text.strip('"'), t.start, value[-1].end, value))
    if len({e.key for e in entries}) != len(entries):
        _refuse(f"{what}: a key appears twice")
    return entries


def _until_separator(toks: list[Tok], i: int, last: int, newline_ends: bool) -> tuple[list[Tok], int]:
    """Collect one element's tokens, up to a comma (or newline) outside brackets.

    Args:
        toks: Tokens of the whole list or object.
        i: Where the element starts.
        last: Index of the closing bracket.
        newline_ends: Whether a newline also ends the element (true in objects).

    Returns:
        (the element's tokens, index after the separator).
    """
    value: list[Tok] = []
    depth = 0
    while i < last:
        t = toks[i]
        if depth == 0 and (_is(t, ",") or (newline_ends and t.kind == "newline")):
            return value, i + 1
        if t.kind == "op":
            depth += (t.text in _CLOSERS) - (t.text in _CLOSERS.values())
        value.append(t)
        i += 1
    return value, i


# --------------------------------------------------------------------------- #
# The stack before and after
# --------------------------------------------------------------------------- #

ADDRESS_RE = re.compile(r'([A-Za-z0-9_]+)\.([A-Za-z0-9_-]+)(?:\["([^"\\$%\n]+)"\])?')
# checkov looks for its skips in raw lines, so these are compared as lines, not as comments.
_SCANNER_RE = re.compile(r"checkov|bridgecrew|cortex:|tflint|tfsec|trivy|terrascan|kics|nosec", re.I)


def split_address(address: str) -> tuple[str, str, str | None]:
    """Split a resource address of the root module.

    Args:
        address: Such as `aws_ebs_volume.fixture["data"]`.

    Returns:
        (resource type, name, for_each key or None).

    Raises:
        ValueError: If it isn't one (modules, data sources and count indexes aren't supported).
    """
    m = ADDRESS_RE.fullmatch(address)
    if not m or m.group(1) in ("data", "module"):
        raise ValueError(f"`{address}` isn't a resource address the edit guard supports "
                         '(type.name or type.name["key"])')
    return m.group(1), m.group(2), m.group(3)


class _Stack:
    """One stack's code before and after an edit that changed exactly one file."""

    def __init__(self, stack: str, before: dict[str, str], after: dict[str, str]):
        """Compare the two versions and parse them.

        Args:
            stack: Stack directory.
            before: Path -> content of every Terraform file in the stack.
            after: The same after the edit.
        """
        added, removed = sorted(set(after) - set(before)), sorted(set(before) - set(after))
        if added or removed:
            _refuse(f"files may not be added or removed ({', '.join(added + removed)}); edit an existing file")
        changed = sorted(p for p in before if before[p] != after[p])
        if len(changed) != 1:
            _refuse("the edit changes nothing" if not changed else
                    f"the edit changes {len(changed)} files ({', '.join(changed)}); only the proposal's resource may change")
        root = {p for p in before if posixpath.dirname(p) == stack}
        odd = sorted(p for p in root if not p.endswith(".tf") or posixpath.basename(p) == "override.tf"
                     or p.endswith("_override.tf"))
        if odd:
            _refuse(f"can't check a stack that uses JSON or override files ({', '.join(odd)})")
        if changed[0] not in root:
            _refuse(f"{changed[0]} isn't directly in {stack}/")
        self.files = [_read(p, before[p]) for p in sorted(root)]
        self.old = next(f for f in self.files if f.path == changed[0])
        self.new = _read(changed[0], after[changed[0]])
        steering = lambda text: Counter(l.strip() for l in text.splitlines() if _SCANNER_RE.search(l))
        if steering(self.new.text) - steering(self.old.text):
            _refuse("the edit adds or changes a line that steers a scanner (checkov, tflint, ...)")

    def resources(self, rtype: str) -> list[tuple[File, Block]]:
        """Every resource block of a type, before the edit.

        Args:
            rtype: Resource type.

        Returns:
            (file, block) pairs.
        """
        return [(f, b) for f in self.files for b in f.items
                if b.type == "resource" and len(b.labels) == 2 and b.labels[0] == rtype]

    def target(self, rtype: str, name: str) -> tuple[File, Block]:
        """Find the resource block being changed, before the edit.

        Args:
            rtype: Resource type.
            name: Resource name.

        Returns:
            (file, block).
        """
        found = [(f, b) for f, b in self.resources(rtype) if b.labels[1] == name]
        if len(found) != 1:
            _refuse(f'resource "{rtype}" "{name}" is defined {len(found)} times in this stack, expected once')
        return found[0]

    def same_outside(self, start: int, end: int) -> int:
        """Check that nothing outside a span of the old file changed.

        Args:
            start: Where the span starts.
            end: Where it ends.

        Returns:
            Where the span ends in the new file.
        """
        old, new = self.old.text, self.new.text
        tail = old[end:]
        new_end = len(new) - len(tail)
        if new_end < start or new[:start] != old[:start] or new[new_end:] != tail:
            _refuse("the edit changes code outside the proposal's resource")
        return new_end

    def edited_block(self, file: File, block: Block) -> Block:
        """Find the new version of a block, after checking that only that block changed.

        Args:
            file: The file that defines it.
            block: The block before the edit.

        Returns:
            The block after the edit.
        """
        if file is not self.old:
            _refuse(f"the edit changes {self.old.path}, but the proposal's resource is in {file.path}")
        end = self.same_outside(block.start, block.end)
        i = self.old.items.index(block)
        new = self.new.items[i] if len(self.new.items) == len(self.old.items) else None
        if new is None or (new.start, new.end) != (block.start, end) or (new.type, new.labels) != (block.type, block.labels):
            _refuse("the edit adds, removes or renames a block")
        return new

    def only_attr_changed(self, file: File, block: Block, name: str) -> tuple[Attr | None, Attr]:
        """Check that one attribute of a block is the only thing that changed.

        Args:
            file: The file that defines the block.
            block: The block before the edit.
            name: The attribute.

        Returns:
            (the attribute before, or None; the attribute after).
        """
        new = self.edited_block(file, block)
        rest = lambda b: [_item_sig(x) for x in b.items if not (isinstance(x, Attr) and x.name == name)]
        if rest(block) != rest(new):
            _refuse(f"only {name} may change in {'.'.join(block.labels)}")
        before, after = block.attr(name), new.attr(name)
        if after is None:
            _refuse(f"{name} may not be removed")
        if before is not None and _sig(before.value) == _sig(after.value):
            _refuse(f"{name} doesn't change")
        return before, after


def _instances(block: Block, key: str | None) -> None:
    """Check that the address fits how the block makes instances.

    Args:
        block: The resource block.
        key: The address's for_each key, or None.
    """
    name = ".".join(block.labels)
    if block.attr("count"):
        _refuse(f"{name} uses count; its instances can't be edited one by one")
    if key is None and block.attr("for_each"):
        _refuse(f"{name} uses for_each; the address needs its key")
    if key is not None and not block.attr("for_each"):
        _refuse(f"{name} has no for_each, so it has no [\"{key}\"]")


def _single(block: Block, key: str | None, what: str) -> None:
    """Refuse edits to a shared block that would reach every for_each instance.

    Args:
        block: The resource block.
        key: The address's for_each key, or None.
        what: What the edit would change.
    """
    _instances(block, key)
    if key is not None:
        _refuse(f"{'.'.join(block.labels)} is shared by every for_each instance, so changing its {what} "
                "would change all of them")


# --------------------------------------------------------------------------- #
# The edits
# --------------------------------------------------------------------------- #

def _resize(s: _Stack, rtype: str, name: str, key: str | None, allowed: dict) -> str:
    """Accept a new plain value for the resource's size attribute.

    Args:
        s: The stack.
        rtype: Resource type.
        name: Resource name.
        key: for_each key, or None.
        allowed: The allowed edits.

    Returns:
        The plan action.
    """
    attr = allowed["resize"].get(rtype)
    if attr is None:
        _refuse(f"resizing {rtype} isn't allowed by terraform_edits in config.yaml")
    file, block = s.target(rtype, name)
    _single(block, key, attr)
    _, after = s.only_attr_changed(file, block, attr)
    kind, pattern = RESIZE[rtype][attr]
    v = after.value
    text = v[0].text[1:-1] if v[0].kind == "string" else v[0].text
    if len(v) != 1 or v[0].kind != kind or not v[0].plain or not re.fullmatch(pattern, text):
        _refuse(f"{attr} must be set to a plain {kind}, such as "
                + ('"t3.small"' if kind == "string" else "256"))
    return "update"


def _turns_on_snapshot(s: _Stack, rtype: str, name: str) -> bool:
    """Does this edit keep the resource and change its final_snapshot?

    Args:
        s: The stack.
        rtype: Resource type.
        name: Resource name.

    Returns:
        True if it should be checked as the snapshot step rather than as a deletion.
    """
    if rtype != SNAPSHOT_TYPE:
        return False
    value = lambda f: [_sig(a.value) if (a := b.attr("final_snapshot")) else None
                       for b in f.items if b.type == "resource" and b.labels == [rtype, name]]
    old, new = value(s.old), value(s.new)
    return len(new) == 1 and old != new


def _snapshot(s: _Stack, rtype: str, name: str, key: str | None, allowed: dict) -> str:
    """Accept switching on final_snapshot for one volume.

    Args:
        s: The stack.
        rtype: Resource type.
        name: Resource name.
        key: for_each key, or None.
        allowed: The allowed edits.

    Returns:
        The plan action.
    """
    if not allowed["snapshot_before_delete"]:
        _refuse("adding final_snapshot isn't allowed by terraform_edits in config.yaml, "
                "so a deletion that needs a snapshot needs a person")
    file, block = s.target(rtype, name)
    _instances(block, key)
    before, after = s.only_attr_changed(file, block, "final_snapshot")
    if before is not None and _sig(before.value) != [("ident", "false")]:
        _refuse("final_snapshot is already set, possibly for another volume; it may not be changed")
    want, form = [("ident", "true")], "true"
    if key is not None:
        want = [("ident", "each"), ("op", "."), ("ident", "key"), ("op", "=="), ("string", f'"{key}"')]
        form = f'each.key == "{key}"'
    if _sig(after.value) != want:
        _refuse(f"final_snapshot must be exactly `{form}` for this volume")
    return "update"


def _delete(s: _Stack, rtype: str, name: str, key: str | None, allowed: dict) -> str:
    """Accept removing a resource block, or one entry of its for_each map.

    Args:
        s: The stack.
        rtype: Resource type.
        name: Resource name.
        key: for_each key, or None.
        allowed: The allowed edits.

    Returns:
        The plan action.
    """
    if rtype not in allowed["delete"]:
        _refuse(f"deleting {rtype} isn't allowed by terraform_edits in config.yaml")
    file, block = s.target(rtype, name)
    _instances(block, key)
    for lc in block.blocks("lifecycle"):
        guard = lc.attr("prevent_destroy")
        if guard and _sig(guard.value) != [("ident", "false")]:
            _refuse(f"{rtype}.{name} has prevent_destroy")
    if key is None:
        _remove_block(s, file, block)
    else:
        _remove_entry(s, file, block, key)
    return "delete"


def _remove_block(s: _Stack, file: File, block: Block) -> None:
    """Check that a block, and only that block, was removed.

    Args:
        s: The stack.
        file: The file that defines it.
        block: The block.
    """
    if file is not s.old:
        _refuse(f"the edit changes {s.old.path}, but the proposal's resource is in {file.path}")
    items, i = s.old.items, s.old.items.index(block)
    start = items[i - 1].end if i else 0
    end = items[i + 1].start if i + 1 < len(items) else len(s.old.text)
    new_end = s.same_outside(start, end)
    left = s.new.items
    # The rest is byte-identical, so it's enough that no block starts in the gap that was left.
    if len(left) != len(items) - 1 or any(start <= b.start < new_end for b in left):
        _refuse(f"the edit must remove the whole {'.'.join(block.labels)} block and nothing else")
    _other_comments_kept(s, (start, end), (block.start, block.end), (start, new_end))


def _remove_entry(s: _Stack, file: File, block: Block, key: str) -> None:
    """Check that one entry, and only that entry, was removed from the block's for_each map.

    Args:
        s: The stack.
        file: The file that defines the block.
        block: The resource block.
        key: The entry's key.
    """
    source = block.attr("for_each")
    sig = _sig(source.value)
    if len(sig) == 3 and sig[:2] == [("ident", "local"), ("op", ".")] and sig[2][0] == "ident":
        local = sig[2][1]
        what = f"local.{local}"
        found = [(f, a) for f in s.files for b in f.items if b.type == "locals" and (a := b.attr(local))]
        if len(found) != 1:
            _refuse(f"{what} is defined {len(found)} times, expected once")
        uses = sum(_uses_of_local(f, local) for f in s.files)
        if uses != 1:
            _refuse(f"{what} is used in {uses} places, so removing an entry could change other resources")
        file, source = found[0]
    else:
        what = "for_each"
    if file is not s.old:
        _refuse(f"the edit changes {s.old.path}, but {what} is in {file.path}")

    start, end = source.span
    entries = _object(source.value, what)
    i = next((n for n, e in enumerate(entries) if e.key == key), None)
    if i is None:
        _refuse(f'{what} has no entry "{key}"')
    new_end = s.same_outside(start, end)
    new_source = _attr_at(s.new, source.start)
    if new_source is None or new_source.name != source.name or new_source.span != (start, new_end):
        _refuse(f"the edit must only remove \"{key}\" from {what}")
    left = _object(new_source.value, what)
    if [e.key for e in left] != [e.key for n, e in enumerate(entries) if n != i]:
        _refuse(f"the edit must remove exactly the entry \"{key}\" from {what}")
    # Everything before and after the gap must be the same, comments included. Only spacing may
    # differ, because `terraform fmt` re-aligns the entries that stay.
    code = lambda f, a, b: _sig([t for t in f.toks if a <= t.start < b])
    head_old, head_new = (entries[i - 1].end, left[i - 1].end) if i else (start + 1, start + 1)
    tail_old = entries[i + 1].start if i + 1 < len(entries) else end - 1
    tail_new = left[i].start if i < len(left) else new_end - 1
    if code(s.old, start, head_old) != code(s.new, start, head_new) or \
            code(s.old, tail_old, end) != code(s.new, tail_new, new_end):
        _refuse(f"the edit changes other entries of {what}")
    _other_comments_kept(s, (head_old, tail_old), (entries[i].start, entries[i].end), (head_new, tail_new))


def _other_comments_kept(s: _Stack, gap: tuple[int, int], item: tuple[int, int],
                         new_gap: tuple[int, int]) -> None:
    """Check that removing an item kept the comments that aren't its own.

    Its own are the ones on its lines and directly above it, without a blank line between.

    Args:
        s: The stack.
        gap: From the end of the previous item to the start of the next one, before the edit.
        item: Where the removed item was.
        new_gap: The same gap after the edit.
    """
    text = s.old.text
    inside = [c for c in s.old.comments if gap[0] <= c.start < gap[1]]
    above = [c for c in inside if c.end <= item[0]]
    below = [c.text for c in inside if c.start >= item[1] and "\n" in text[item[1]:c.start]]
    edge = item[0]
    while above and text[above[-1].end:edge].strip(" \t") in ("", "\n") and \
            (gap[0] == 0 or "\n" in text[gap[0]:above[-1].start]):  # not at the end of the previous item's line
        edge = above.pop().start
    now = [c.text for c in s.new.comments if new_gap[0] <= c.start < new_gap[1]]
    first = [c.text for c in above]
    if len(now) < len(first) + len(below) or now[:len(first)] != first or now[len(now) - len(below):] != below:
        _refuse("the edit changes comments that don't belong to the removed resource")


def _attr_at(file: File, start: int) -> Attr | None:
    """Find the attribute of a top-level block that starts at an offset.

    Args:
        file: The parsed file.
        start: The offset.

    Returns:
        The attribute, or None.
    """
    return next((a for b in file.items for a in b.items if isinstance(a, Attr) and a.start == start), None)


def _uses_of_local(file: File, name: str) -> int:
    """Count uses of a local value, including the ones inside strings.

    Args:
        file: The parsed file.
        name: The local's name.

    Returns:
        How many times it's used. An access this can't follow (`local[...]`) is refused.
    """
    text = list(file.text)
    for c in file.comments:
        text[c.start:c.end] = " " * (c.end - c.start)
    code = "".join(text)
    if re.search(r"\blocal\s*\[", code):
        _refuse(f"{file.path} uses local[...], so the uses of local.{name} can't be counted")
    # May count too many (such as "x-local.name"), never too few.
    return len(re.findall(rf"\blocal\s*\.\s*{re.escape(name)}(?![\w-])", code))


# ---- IAM ---------------------------------------------------------------------

class _Unknown:
    """A value that isn't a plain literal. Equal only to the same code."""

    def __init__(self, toks: list[Tok]):
        """Keep the code of the value.

        Args:
            toks: Its tokens.
        """
        self.sig = tuple(t for t in _sig(toks) if t[0] != "newline")

    def __eq__(self, other: object) -> bool:
        """Compare by code.

        Args:
            other: The other value.

        Returns:
            True if both are the same code.
        """
        return isinstance(other, _Unknown) and self.sig == other.sig

    __hash__ = None  # type: ignore[assignment]


def _literal(toks: list[Tok]) -> Any:
    """Read a literal string, number, bool, list or map.

    Args:
        toks: The value's tokens, without comments.

    Returns:
        The Python value; the parts that aren't plain literals become _Unknown.
    """
    toks = list(toks)
    while toks and toks[-1].kind == "newline":
        toks.pop()
    while toks and toks[0].kind == "newline":
        toks.pop(0)
    if not toks:
        _refuse("the policy has an empty value")
    if len(toks) == 1:
        t = toks[0]
        if t.kind == "string" and t.plain:
            return t.text[1:-1]
        if t.kind == "number":
            return ("number", t.text)
        if t.kind == "ident" and t.text in ("true", "false"):
            return ("bool", t.text)
        return _Unknown(toks)
    if _is(toks[0], "[") and _is(toks[-1], "]") and _closes_at_end(toks):
        out, i, last = [], 1, len(toks) - 1
        while i < last:
            if toks[i].kind == "newline":
                i += 1
                continue
            item, i = _until_separator(toks, i, last, newline_ends=False)
            if item and item[0].kind == "ident" and item[0].text == "for":
                return _Unknown(toks)
            out.append(_literal(item))
        return out
    if _is(toks[0], "{") and _is(toks[-1], "}") and _closes_at_end(toks):
        if next((t.text for t in toks[1:] if t.kind != "newline"), "") == "for":
            return _Unknown(toks)
        entries = _object(toks, "the policy")
        if len({e.key.lower() for e in entries}) != len(entries):  # IAM ignores case in condition keys
            _refuse("the policy has two keys that differ only in case")
        return {e.key: _literal(e.value) for e in entries}
    return _Unknown(toks)


def _closes_at_end(toks: list[Tok]) -> bool:
    """Is the last token the one that closes the first?

    Args:
        toks: Tokens that start with an opening bracket.

    Returns:
        False for code such as `[a] + [b]`.
    """
    depth = 0
    for i, t in enumerate(toks):
        if t.kind == "op":
            depth += (t.text in _CLOSERS) - (t.text in _CLOSERS.values())
        if depth == 0:
            return i == len(toks) - 1
    return False


def _policy(attr: Attr | None, which: str) -> tuple[dict, list[dict]]:
    """Read a `policy = jsonencode({...})` attribute.

    Args:
        attr: The attribute.
        which: "current" or "new", for messages.

    Returns:
        (everything except the statements, the statements).
    """
    v = [] if attr is None else attr.value
    if len(v) < 4 or v[0].text != "jsonencode" or not _is(v[1], "(") or not _is(v[-1], ")") or not _closes_at_end(v[1:]):
        _refuse(f"the {which} policy isn't written as jsonencode({{ ... }}), so it can't be compared")
    doc = _literal(v[2:-1])
    if not isinstance(doc, dict) or not set(doc) <= {"Version", "Id", "Statement"} or "Statement" not in doc:
        _refuse(f"can't read the {which} policy: expected only Version, Id and Statement")
    statements = doc.pop("Statement")
    statements = statements if isinstance(statements, list) else [statements]
    if not statements or not all(isinstance(x, dict) for x in statements):
        _refuse(f"can't read the statements of the {which} policy")
    return doc, statements


def _as_list(value: Any) -> list:
    """A policy value that may be one item or a list.

    Args:
        value: The value.

    Returns:
        It as a list.
    """
    return value if isinstance(value, list) else [value]


def _same_statement(a: dict, b: dict) -> bool:
    """Are two statements the same, apart from their Sid?

    Args:
        a: A statement.
        b: Another.

    Returns:
        True if they are.
    """
    rest = lambda x: {k: _as_list(v) for k, v in x.items() if k != "Sid"}
    return rest(a) == rest(b)


def _within(new: str, old: str) -> bool:
    """Does the pattern `old` match everything the pattern `new` can match?

    `*` stands for any text and `?` for one character. A wildcard in `new` is only covered by a
    wildcard in `old` that is at least as wide, so True is always right; False may be cautious.

    Args:
        new: The new pattern.
        old: The old pattern.

    Returns:
        True if `new` is no wider than `old`.
    """
    row = [True] + [False] * len(new)  # row[j]: the part of `old` read so far covers new[:j]
    for o in old:
        nxt = [row[0] and o == "*"] + [False] * len(new)
        for j, n in enumerate(new, 1):
            if o == "*":
                nxt[j] = row[j] or nxt[j - 1]
            elif o == "?":
                nxt[j] = row[j - 1] and n != "*"
            else:
                nxt[j] = row[j - 1] and n == o
        row = nxt
    return row[-1]


def _action_within(new: str, old: Any) -> bool:
    """Is an action covered by an old one? Action names ignore case.

    Args:
        new: The new action.
        old: The old action.

    Returns:
        True if it is.
    """
    return isinstance(old, str) and "$" not in old and _within(new.lower(), old.lower())


def _resource_within(new: str, old: Any) -> bool:
    """Is a resource ARN covered by an old one? Compared part by part, as wildcards don't cross ARN parts.

    Args:
        new: The new ARN or pattern.
        old: The old one.

    Returns:
        True if it is.
    """
    if old == "*":
        return True
    if not isinstance(old, str) or "$" in old:
        return False
    a, b = new.split(":", 5), old.split(":", 5)
    return len(a) == len(b) == 6 and all(_within(x, y) for x, y in zip(a, b))


def _condition_within(new: Any, old: Any) -> bool:
    """Does the new condition keep every old one? More conditions are fine: all of them must hold.

    Args:
        new: The new statement's Condition ({} if none).
        old: The old statement's Condition ({} if none).

    Returns:
        True if it does.
    """
    if not isinstance(old, dict) or not isinstance(new, dict):
        return False
    for op, keys in old.items():
        if not isinstance(keys, dict) or not isinstance(new.get(op), dict):
            return False
        for k, v in keys.items():
            if k not in new[op] or _as_list(new[op][k]) != _as_list(v):
                return False
    return True


def _has_unknown(value: Any) -> bool:
    """Does a value contain anything that isn't a plain literal?

    Args:
        value: A value from _literal.

    Returns:
        True if it does.
    """
    if isinstance(value, dict):
        return any(_has_unknown(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_unknown(v) for v in value)
    return isinstance(value, _Unknown)


def _narrow_iam(s: _Stack, rtype: str, name: str, key: str | None, allowed: dict) -> str:
    """Accept new policy statements that grant nothing the old ones didn't.

    Args:
        s: The stack.
        rtype: Resource type.
        name: Resource name.
        key: for_each key, or None.
        allowed: The allowed edits.

    Returns:
        The plan action.
    """
    if rtype not in allowed["narrow_iam"]:
        _refuse(f"changing {rtype} isn't allowed by terraform_edits in config.yaml")
    file, block = s.target(rtype, name)
    _single(block, key, "policy")
    before, after = s.only_attr_changed(file, block, "policy")
    old_rest, old = _policy(before, "current")
    new_rest, new = _policy(after, "new")
    if old_rest != new_rest:
        _refuse("only the policy's Statement may change")
    if len(old) == len(new) and all(_same_statement(a, b) for a, b in zip(old, new)):
        _refuse("the policy's permissions don't change")

    for st in new:
        extra = sorted(set(st) - {"Sid", "Effect", "Action", "Resource", "Condition"})
        if extra:
            _refuse(f"a policy statement may not use {', '.join(extra)}")
        if any(_same_statement(st, o) for o in old):
            continue  # unchanged, so it may keep references to other resources
        if _has_unknown(st):
            _refuse("new policy statements must be plain literal values (no references, functions or ${...})")
        _check_statement(st, [o for o in old if o.get("Effect") == "Allow"])
    for o in old:
        if o.get("Effect") != "Allow" and not any(_same_statement(o, st) for st in new):
            _refuse("every existing Deny statement must stay exactly as it is")
    return "update"


def _check_statement(st: dict, old_allows: list[dict]) -> None:
    """Check one new, fully literal statement against the old Allow statements.

    Args:
        st: The new statement.
        old_allows: The old Allow statements.
    """
    actions, resources = _as_list(st.get("Action")), _as_list(st.get("Resource"))
    texts = [*actions, *resources, st.get("Sid", "")]
    if not all(isinstance(x, str) for x in texts) or not actions or not resources:
        _refuse("a policy statement needs Action and Resource, as text or lists of text")
    if not (all(re.fullmatch(r"\*|[A-Za-z0-9-]+:[A-Za-z0-9*?]+", a) for a in actions)
            and all(re.fullmatch(r"\*|arn:[^\s:]*:[^\s:]*:[^\s:]*:[^\s:]*:\S+", r) for r in resources)
            and re.fullmatch(r"[A-Za-z0-9]*", st.get("Sid", ""))):
        _refuse("a policy statement has a malformed Action, Resource or Sid")
    if not isinstance(st.get("Condition", {}), dict):
        _refuse("can't read a policy statement's Condition")
    if st.get("Effect") == "Deny":
        return  # one more Deny only takes permissions away
    if st.get("Effect") != "Allow":
        _refuse("a policy statement's Effect must be Allow or Deny")
    for a in actions:
        for r in resources:
            if "$" in a or "$" in r:
                _refuse(f"can't compare {a} on {r}")
            if not any(_condition_within(st.get("Condition", {}), o.get("Condition", {}))
                       and "NotAction" not in o and "NotResource" not in o
                       and any(_action_within(a, x) for x in _as_list(o.get("Action")))
                       and any(_resource_within(r, x) for x in _as_list(o.get("Resource")))
                       for o in old_allows):
                _refuse(f"can't show that the current policy already allows {a} on {r} under the same "
                        "conditions; the new policy may only take permissions away")


# ---- S3 lifecycle --------------------------------------------------------------

def _bucket_ref(toks: list[Tok]) -> tuple[str, str | None] | None:
    """Read a reference such as `aws_s3_bucket.logs.id`.

    Args:
        toks: The expression.

    Returns:
        (bucket resource name, for_each key or None), or None if it's anything else.
    """
    sig = _sig(toks)
    if len(sig) < 5 or sig[0] != ("ident", "aws_s3_bucket") or sig[1] != ("op", ".") or sig[2][0] != "ident":
        return None
    name, rest, key = sig[2][1], sig[3:], None
    if rest[0] == ("op", "["):
        if len(rest) != 5 or toks[4].kind != "string" or not toks[4].plain or rest[2] != ("op", "]"):
            return None
        key, rest = toks[4].text[1:-1], rest[3:]
    return (name, key) if rest in ([("op", "."), ("ident", "id")], [("op", "."), ("ident", "bucket")]) else None


def _lifecycle(s: _Stack, rtype: str, name: str, key: str | None, allowed: dict) -> str:
    """Accept one new lifecycle configuration with transitions and the cleanup of unfinished uploads.

    Args:
        s: The stack.
        rtype: Resource type.
        name: Resource name.
        key: for_each key, or None.
        allowed: The allowed edits.

    Returns:
        The plan action.
    """
    if not allowed["s3_lifecycle_transitions"]:
        _refuse("adding a lifecycle configuration isn't allowed by terraform_edits in config.yaml")
    if rtype != LIFECYCLE_TYPE or key is not None:
        _refuse(f"a storage class change must add one {LIFECYCLE_TYPE}, and its address is the new resource")
    if any(b.labels[1] == name for _, b in s.resources(rtype)):
        _refuse(f"{rtype}.{name} already exists; only a new lifecycle configuration may be added")

    old, new = s.old.items, s.new.items
    i = next((n for n, b in enumerate(new) if b.type == "resource" and b.labels == [rtype, name]), None)
    if i is None or len(new) != len(old) + 1:
        _refuse(f'the edit must add exactly one block, resource "{rtype}" "{name}"')
    start = old[i - 1].end if i else 0
    end = old[i].start if i < len(old) else len(s.old.text)
    new_end = s.same_outside(start, end)
    if not start <= new[i].start < new_end:
        _refuse("the edit changes other blocks")
    kept = [t.text for t in s.old.comments if start <= t.start < end]
    there = iter(t.text for t in s.new.comments if start <= t.start < new_end)
    if not all(c in there for c in kept):
        _refuse("the edit removes comments next to the new block")
    _check_lifecycle_block(s, new[i])
    return "create"


def _check_lifecycle_block(s: _Stack, block: Block) -> None:
    """Check the new lifecycle configuration: whose bucket it is, and that its rules can't delete objects.

    Aborting an unfinished upload removes its leftover parts, never a stored object. checkov
    (CKV_AWS_300) wants it in a rule for the whole bucket, so that is required here too: the
    synthesizer then hears about it right away, not from CI.

    Args:
        s: The stack.
        block: The new block.
    """
    _only(block, {"bucket"}, {"rule"})
    bucket = block.attr("bucket")
    ref = _bucket_ref(bucket.value) if bucket else None
    if ref is None:
        _refuse("bucket must refer to a bucket of this stack, such as aws_s3_bucket.logs.id")
    owner = s.target("aws_s3_bucket", ref[0])[1]
    _instances(owner, ref[1])
    if owner.blocks("lifecycle_rule") or owner.blocks("dynamic"):
        _refuse(f"aws_s3_bucket.{ref[0]} has lifecycle rules of its own")
    for _, other in s.resources(LIFECYCLE_TYPE):
        # S3 keeps one configuration per bucket: a second one would replace the first one's rules.
        used = other.attr("bucket")
        sig = _sig(used.value) if used else []
        if sig[:2] != [("ident", "aws_s3_bucket"), ("op", ".")] or len(sig) < 3 or sig[2][1] == ref[0]:
            _refuse(f"can't show that {'.'.join(other.labels)} is for a different bucket; "
                    "a bucket has only one lifecycle configuration")
    if not block.blocks("rule"):
        _refuse("the lifecycle configuration has no rule")
    has_transition = cleans_up = False
    for rule in block.blocks("rule"):
        _only(rule, {"id", "status"}, {"filter", "transition", "noncurrent_version_transition", ABORT_BLOCK})
        _plain(rule, "id", "string", r"[\w .:/-]+")
        _plain(rule, "status", "string", "Enabled")
        for f in rule.blocks("filter"):
            _only(f, {"prefix", "object_size_greater_than", "object_size_less_than"}, set())
            for a in f.items:
                _plain(f, a.name, *(("string", r"[^\"]*") if a.name == "prefix" else ("number", r"\d+")))
        moves = [(t, "days") for t in rule.blocks("transition")]
        moves += [(t, "noncurrent_days") for t in rule.blocks("noncurrent_version_transition")]
        aborts = rule.blocks(ABORT_BLOCK)
        if not moves and not aborts:
            _refuse(f"a lifecycle rule needs at least one transition or {ABORT_BLOCK}")
        for a in aborts:
            _only(a, {"days_after_initiation"}, set())
            _plain(a, "days_after_initiation", "number", "[0-9]{1,4}")
            if int(a.attr("days_after_initiation").value[0].text) < MIN_ABORT_DAYS:
                _refuse(f"days_after_initiation must be at least {MIN_ABORT_DAYS}, so slow uploads aren't cut off")
        filters = rule.blocks("filter")
        has_transition = has_transition or bool(moves)
        cleans_up = cleans_up or (bool(aborts) and len(filters) == 1 and not filters[0].items)
        for t, days in moves:
            _only(t, {days, "storage_class"}, set())
            _plain(t, days, "number", r"\d+")
            _plain(t, "storage_class", "string", "|".join(STORAGE_CLASSES))
    if not has_transition:
        _refuse("the lifecycle configuration needs at least one transition")
    if not cleans_up:
        _refuse(f"one rule with an empty `filter {{}}` must have {ABORT_BLOCK} (checkov CKV_AWS_300); "
                "if the transition is limited to a prefix, add a second rule for it")


def _only(block: Block, attrs: set[str], blocks: set[str]) -> None:
    """Refuse a block that contains anything not listed.

    Args:
        block: The block.
        attrs: Attributes it may set.
        blocks: Blocks it may contain (without labels).
    """
    for x in block.items:
        ok = x.name in attrs if isinstance(x, Attr) else x.type in blocks and not x.labels
        if not ok:
            _refuse(f"{x.name if isinstance(x, Attr) else x.type} isn't allowed in {block.type}: "
                    f"a new lifecycle configuration may only contain transitions and {ABORT_BLOCK}")


def _plain(block: Block, name: str, kind: str, pattern: str) -> None:
    """Require an attribute to be one plain literal that matches a pattern.

    Args:
        block: The block.
        name: The attribute.
        kind: "string" or "number".
        pattern: Pattern for the whole value.
    """
    a = block.attr(name)
    v = a.value if a else []
    text = v[0].text[1:-1] if v and v[0].kind == "string" else (v[0].text if v else "")
    if len(v) != 1 or v[0].kind != kind or not v[0].plain or not re.fullmatch(pattern, text):
        _refuse(f"{block.type}: {name} must be a plain {kind}"
                + (f" ({pattern.replace('|', ', ')})" if re.fullmatch(r"[\w|]+", pattern) else ""))


# --------------------------------------------------------------------------- #
# The check
# --------------------------------------------------------------------------- #

def check_edit(stack: str, before: dict[str, str], after: dict[str, str], change_kind: str | None,
               address: str, allowed: dict) -> Verdict:
    """Decide whether an edit is one the AI may make.

    Args:
        stack: Stack directory.
        before: Path -> full content of every .tf and .tf.json file in the stack, before the edit.
        after: The same after the edit.
        change_kind: The proposal's change_kind.
        address: The one resource address the edit is for (the new address for a lifecycle rule).
        allowed: The `terraform_edits` section, as a plain dict.

    Returns:
        The verdict: accepted, or refused with a reason.
    """
    try:
        allowed = check_allowed(allowed)
        if not kind_supported(change_kind, allowed):
            _refuse(f"no allowed edit can carry out a {change_kind!r} change; it needs a person")
        rtype, name, key = split_address(address)
        s = _Stack(stack, before, after)
        edit = KIND_EDITS[change_kind][0]
        if change_kind == "delete" and _turns_on_snapshot(s, rtype, name):
            edit = "snapshot_before_delete"
        check = {"resize": _resize, "delete": _delete, "snapshot_before_delete": _snapshot,
                 "narrow_iam": _narrow_iam, "s3_lifecycle_transitions": _lifecycle}[edit]
        return Verdict(True, edit=edit, action=check(s, rtype, name, key, allowed))
    except (_Refused, ValueError) as e:
        return Verdict(False, reason=str(e))
    except Exception as e:  # deep nesting, or a bug here: never accept what wasn't fully checked
        return Verdict(False, reason=f"the edit guard couldn't check this edit ({type(e).__name__})")
