"""json_schema.py: each keyword it supports, the paths it names, and the schemas it refuses."""

import contextlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest

import json_schema

SCHEMA = {
    "$defs": {"shape": {"type": "array", "prefixItems": [{"type": "integer", "minimum": 1}, {"type": "integer"}],
                        "minItems": 2, "maxItems": 2}},
    "type": "object",
    "required": ["name"],
    "additionalProperties": False,
    "properties": {
        "name": {"type": "string", "pattern": "^[a-z]+$", "maxLength": 8},
        "mode": {"enum": ["full", "sparse"]},
        "shapes": {"type": "object", "propertyNames": {"pattern": "^[a-z]+$"},
                   "additionalProperties": {"$ref": "#/$defs/shape"}},
        "ids": {"type": "array", "items": {"type": "integer"}, "uniqueItems": True},
        "port": {"type": "integer", "exclusiveMinimum": 0, "maximum": 65535},
        "either": {"oneOf": [{"type": "string"}, {"type": "integer"}]},
        "flag": {"const": True},
        "webhook": {"type": "object", "properties": {"secret_path": {"type": "string"}}},
    },
    "if": {"required": ["webhook"]},
    "then": {"required": ["port"]},
}


def errors(document, schema=SCHEMA):
    return json_schema.errors(schema, document)


class ValidatorTest(unittest.TestCase):
    def test_a_valid_document_has_no_errors(self):
        self.assertEqual(errors({"name": "acme", "mode": "full", "shapes": {"small": [1, 2]}, "ids": [1001, 1002],
                                 "port": 8787, "either": 3, "flag": True, "webhook": {}}), [])

    def test_each_error_names_its_field(self):
        cases = [({}, "name", "is required"),
                 ({"name": "Acme"}, "name", "must match"),
                 ({"name": "acme", "nmae": "x"}, "nmae", "is not a known setting"),
                 ({"name": "acme", "mode": "fast"}, "mode", 'must be one of "full", "sparse", not "fast"'),
                 ({"name": "acme", "shapes": {"small": [0, 2]}}, "shapes.small[0]", "must be at least 1"),
                 ({"name": "acme", "shapes": {"small": [1]}}, "shapes.small", "at least 2 items"),
                 ({"name": "acme", "shapes": {"Big": [1, 2]}}, "shapes.Big", "is not an allowed name"),
                 ({"name": "acme", "ids": [1, 1]}, "ids[1]", "repeats an earlier item"),
                 ({"name": "acme", "ids": [True]}, "ids[0]", "must be integer, not boolean"),
                 ({"name": "acme", "port": 0}, "port", "must be more than 0"),
                 ({"name": "acme", "either": 1.5}, "either", "matches none of the allowed forms"),
                 ({"name": "acme", "flag": 1}, "flag", "must be true"),
                 ({"name": "acme", "webhook": {}}, "port", "is required")]
        for document, path, message in cases:
            with self.subTest(document=document):
                found = errors(document)
                self.assertTrue(any(p == path and message in m for p, m in found), found)

    def test_the_top_level_has_a_readable_name(self):
        self.assertEqual(errors([], {"type": "object"}), [("(top level)", "must be object, not array []")])

    def test_a_schema_with_an_unknown_keyword_or_ref_is_refused(self):
        for schema, code in (({"type": "object", "unevaluatedProperties": False}, "unsupported_keyword"),
                             ({"properties": {"a": {"$ref": "#/$defs/missing"}}}, "unresolved_ref"),
                             ({"properties": {"a": 3}}, "invalid_schema")):
            with self.subTest(code=code), self.assertRaises(json_schema.SchemaError) as caught:
                json_schema.Validator(schema)
            self.assertEqual(caught.exception.code, code)

    def test_the_cli_checks_json_and_jsonl(self):
        tmp = Path(tempfile.mkdtemp(prefix="json-schema-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "s.json").write_text(json.dumps(SCHEMA))
        (tmp / "good.json").write_text(json.dumps({"name": "acme"}))
        (tmp / "rows.jsonl").write_text('{"name": "acme"}\n{"name": 3}\n')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(json_schema.main([str(tmp / "s.json"), str(tmp / "good.json")]), 0)
            self.assertEqual(json_schema.main([str(tmp / "s.json"), str(tmp / "rows.jsonl")]), 1)
        self.assertIn("rows.jsonl:2: name must be string", out.getvalue())


if __name__ == "__main__":
    unittest.main()
