#!/usr/bin/env python3
"""A small JSON Schema validator: the subset of draft 2020-12 the package's schemas use. Stdlib only.

install.sh and doctor check config.json against config.schema.json with it, and the schema tests check the files the
runtime writes (status.json, timelines.jsonl, the route guard's state.json and flips.jsonl) against schemas/. A schema
that uses a keyword this module does not know is refused (`unsupported_keyword`), so a schema never passes a document
only because a rule in it was skipped.

Keywords: $schema, $id, $comment, title, description, default, examples, deprecated, readOnly, format (annotations);
$defs and $ref (local, `#/$defs/<name>`); type, enum, const; properties, required, additionalProperties,
patternProperties, propertyNames, minProperties, maxProperties, dependentRequired; items, prefixItems, minItems,
maxItems, uniqueItems; minimum, maximum, exclusiveMinimum, exclusiveMaximum, multipleOf; minLength, maxLength, pattern;
allOf, anyOf, oneOf, not, if/then/else.

`errors(schema, document)` returns [(path, message)], empty when the document is valid. A path names the field the way
a person writes it: `host.image_copy`, `repositories[0].priority`, or `(top level)`.

CLI: python3 json_schema.py SCHEMA FILE...   (a .jsonl file is checked line by line; exit 1 on any error)
"""

import json
import math
from pathlib import Path
import re
import sys

ANNOTATIONS = {"$schema", "$id", "$comment", "title", "description", "default", "examples", "deprecated", "readOnly",
               "format"}
KEYWORDS = ANNOTATIONS | {
    "$defs", "$ref", "type", "enum", "const", "properties", "required", "additionalProperties", "patternProperties",
    "propertyNames", "minProperties", "maxProperties", "dependentRequired", "items", "prefixItems", "minItems",
    "maxItems", "uniqueItems", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minLength",
    "maxLength", "pattern", "allOf", "anyOf", "oneOf", "not", "if", "then", "else"}
TOP = "(top level)"


class SchemaError(ValueError):
    """The schema itself is refused; `code` names the problem."""

    def __init__(self, code, detail):
        super().__init__(f"{code}: {detail}")
        self.code = code


def _type_of(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _is(value, kind):
    actual = _type_of(value)
    if kind == "number":
        return actual in ("integer", "number")
    if kind == "integer":
        return actual == "integer" or (actual == "number" and math.isfinite(value) and value == int(value))
    return actual == kind


def _equal(a, b):
    """JSON equality: 1 == 1.0, but true is not 1."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_equal(x, y) for x, y in zip(a, b))
    return a == b


def _join(path, key):
    if isinstance(key, int):
        return f"{'' if path == TOP else path}[{key}]"
    return key if path == TOP else f"{path}.{key}"


def _show(value):
    text = json.dumps(value)
    return text if len(text) <= 60 else text[:57] + "..."


class Validator:
    def __init__(self, schema):
        self.root = schema
        self._check_schema(schema, "#")

    def _check_schema(self, schema, where):
        if isinstance(schema, bool):
            return
        if not isinstance(schema, dict):
            raise SchemaError("invalid_schema", f"{where} must be an object or a boolean")
        unknown = sorted(set(schema) - KEYWORDS)
        if unknown:
            raise SchemaError("unsupported_keyword", f"{where} uses {', '.join(unknown)}")
        for key in ("properties", "patternProperties", "$defs"):
            for name, sub in (schema.get(key) or {}).items():
                self._check_schema(sub, f"{where}/{key}/{name}")
        for key in ("additionalProperties", "propertyNames", "items", "not", "if", "then", "else"):
            if key in schema:
                self._check_schema(schema[key], f"{where}/{key}")
        for key in ("prefixItems", "allOf", "anyOf", "oneOf"):
            for index, sub in enumerate(schema.get(key) or []):
                self._check_schema(sub, f"{where}/{key}/{index}")
        if "$ref" in schema:
            self._resolve(schema["$ref"])
        for pattern in (schema.get("patternProperties") or {}):
            re.compile(pattern)
        if "pattern" in schema:
            re.compile(schema["pattern"])

    def _resolve(self, ref):
        match = re.fullmatch(r"#/\$defs/([^/]+)", ref)
        if not match or match[1] not in (self.root.get("$defs") or {}):
            raise SchemaError("unresolved_ref", ref)
        return self.root["$defs"][match[1]]

    def errors(self, document):
        out = []
        self._validate(self.root, document, TOP, out)
        return out

    def _validate(self, schema, value, path, out):
        if schema is True:
            return
        if schema is False:
            out.append((path, "is not allowed here"))
            return
        if "$ref" in schema:
            self._validate(self._resolve(schema["$ref"]), value, path, out)
        kinds = schema.get("type")
        if kinds is not None:
            kinds = [kinds] if isinstance(kinds, str) else kinds
            if not any(_is(value, kind) for kind in kinds):
                out.append((path, f"must be {' or '.join(kinds)}, not {_type_of(value)} {_show(value)}"))
                return
        if "enum" in schema and not any(_equal(value, option) for option in schema["enum"]):
            out.append((path, f"must be one of {', '.join(_show(o) for o in schema['enum'])}, not {_show(value)}"))
        if "const" in schema and not _equal(value, schema["const"]):
            out.append((path, f"must be {_show(schema['const'])}, not {_show(value)}"))
        if isinstance(value, dict):
            self._object(schema, value, path, out)
        elif isinstance(value, list):
            self._array(schema, value, path, out)
        elif isinstance(value, str):
            self._string(schema, value, path, out)
        elif _is(value, "number"):
            self._number(schema, value, path, out)
        for sub in schema.get("allOf", ()):
            self._validate(sub, value, path, out)
        if "anyOf" in schema:
            results = [self._sub(sub, value, path) for sub in schema["anyOf"]]
            if all(results):
                out.append((path, "matches none of the allowed forms: " + "; ".join(
                    f"{p}: {m}" for p, m in min(results, key=len))))
        if "oneOf" in schema:
            results = [self._sub(sub, value, path) for sub in schema["oneOf"]]
            passed = sum(1 for result in results if not result)
            if passed == 0:
                out.append((path, "matches none of the allowed forms: " + "; ".join(
                    f"{p}: {m}" for p, m in min(results, key=len))))
            elif passed > 1:
                out.append((path, f"matches {passed} of the allowed forms; it must match exactly one"))
        if "not" in schema and not self._sub(schema["not"], value, path):
            out.append((path, "matches a form that is not allowed"))
        if "if" in schema:
            branch = "then" if not self._sub(schema["if"], value, path) else "else"
            if branch in schema:
                self._validate(schema[branch], value, path, out)

    def _sub(self, schema, value, path):
        found = []
        self._validate(schema, value, path, found)
        return found

    def _object(self, schema, value, path, out):
        for name in schema.get("required", ()):
            if name not in value:
                out.append((_join(path, name), "is required"))
        for name, wanted in (schema.get("dependentRequired") or {}).items():
            if name in value:
                for other in wanted:
                    if other not in value:
                        out.append((_join(path, other), f"is required when {_join(path, name)} is set"))
        if "minProperties" in schema and len(value) < schema["minProperties"]:
            out.append((path, f"must have at least {schema['minProperties']} entries"))
        if "maxProperties" in schema and len(value) > schema["maxProperties"]:
            out.append((path, f"must have at most {schema['maxProperties']} entries"))
        properties = schema.get("properties") or {}
        patterns = schema.get("patternProperties") or {}
        for name, item in value.items():
            here = _join(path, name)
            if "propertyNames" in schema:
                for _p, message in self._sub(schema["propertyNames"], name, here):
                    out.append((here, f"is not an allowed name: {message}"))
            matched = False
            if name in properties:
                matched = True
                self._validate(properties[name], item, here, out)
            for pattern, sub in patterns.items():
                if re.search(pattern, name):
                    matched = True
                    self._validate(sub, item, here, out)
            if not matched and "additionalProperties" in schema:
                extra = schema["additionalProperties"]
                if extra is False:
                    known = ", ".join(sorted(properties)) or "none"
                    out.append((here, f"is not a known setting (known here: {known})"))
                else:
                    self._validate(extra, item, here, out)

    def _array(self, schema, value, path, out):
        if "minItems" in schema and len(value) < schema["minItems"]:
            out.append((path, f"must have at least {schema['minItems']} items"))
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            out.append((path, f"must have at most {schema['maxItems']} items"))
        if schema.get("uniqueItems"):
            for index, item in enumerate(value):
                if any(_equal(item, earlier) for earlier in value[:index]):
                    out.append((_join(path, index), "repeats an earlier item"))
        prefix = schema.get("prefixItems") or []
        for index, item in enumerate(value):
            if index < len(prefix):
                self._validate(prefix[index], item, _join(path, index), out)
            elif "items" in schema:
                self._validate(schema["items"], item, _join(path, index), out)

    def _string(self, schema, value, path, out):
        if "minLength" in schema and len(value) < schema["minLength"]:
            out.append((path, f"must be at least {schema['minLength']} characters"))
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            out.append((path, f"must be at most {schema['maxLength']} characters"))
        if "pattern" in schema and not re.search(schema["pattern"], value):
            out.append((path, f"must match {schema['pattern']}, not {_show(value)}"))

    def _number(self, schema, value, path, out):
        if "minimum" in schema and value < schema["minimum"]:
            out.append((path, f"must be at least {schema['minimum']}, not {_show(value)}"))
        if "maximum" in schema and value > schema["maximum"]:
            out.append((path, f"must be at most {schema['maximum']}, not {_show(value)}"))
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            out.append((path, f"must be more than {schema['exclusiveMinimum']}, not {_show(value)}"))
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            out.append((path, f"must be less than {schema['exclusiveMaximum']}, not {_show(value)}"))
        if "multipleOf" in schema:
            ratio = value / schema["multipleOf"]
            if not math.isclose(ratio, round(ratio), abs_tol=1e-9):
                out.append((path, f"must be a multiple of {schema['multipleOf']}"))


def errors(schema, document):
    """[(path, message)] of `document` against `schema` (a parsed schema); [] when it is valid."""
    return Validator(schema).errors(document)


def load(path):
    return json.loads(Path(path).read_text())


def format_errors(found, source=""):
    prefix = f"{source}: " if source else ""
    return [f"{prefix}{path} {message}" for path, message in found]


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) < 2:
        print("usage: json_schema.py SCHEMA FILE...", file=sys.stderr)
        return 2
    try:
        validator = Validator(load(argv[0]))
    except (OSError, ValueError) as error:
        print(f"json_schema: {argv[0]}: {error}", file=sys.stderr)
        return 2
    failed = False
    for name in argv[1:]:
        text = Path(name).read_text()
        documents = ([(f"{name}:{n}", json.loads(line)) for n, line in enumerate(text.splitlines(), 1) if line.strip()]
                     if name.endswith(".jsonl") else [(name, json.loads(text))])
        for source, document in documents:
            for line in format_errors(validator.errors(document), source):
                failed = True
                print(line)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
