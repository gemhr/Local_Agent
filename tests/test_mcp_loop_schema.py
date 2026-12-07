"""真实 TaskMesh Schema 可通过 Native Loop 的参数校验。"""

from core.runtime.business_output_schema import schema_matches
from mcp.adapter import _json_type_matches


def test_taskmesh_nullable_cases_schema_accepts_lists_and_preserves_item_validation():
    schema = {
        "type": "object",
        "properties": {"cases": {"type": ["null", "array"], "items": {"type": "string"}}},
        "additionalProperties": False,
    }
    assert schema_matches(schema, {"cases": ["smoke"]})
    assert schema_matches(schema, {"cases": None})
    assert not schema_matches(schema, {"cases": [1]})
    assert not schema_matches(schema, {"cases": "smoke"})
    assert not schema_matches({"type": ["array", "unknown"]}, [])
    assert _json_type_matches(["smoke"], ["null", "array"])
    assert not _json_type_matches("smoke", ["null", "array"])
