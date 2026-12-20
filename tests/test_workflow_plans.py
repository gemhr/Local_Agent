import pytest

from core.agent_platform.workflow_plans import FixedGraph, TaskPlan


def test_ci_condition_and_bounded_return():
    graph = FixedGraph.model_validate(dict(visits=5, nodes=[
        dict(key="read", kind="agent", agent="reader", default=dict(target="check")),
        dict(key="check", kind="verify", fact="errors", cases=[
            dict(value=0, edge=dict(target="SUCCESS")),
            dict(value=1, edge=dict(target="read", back_limit=1)),
        ], default=dict(target="WAIT_USER")),
    ]))
    graph.validate_catalog({"reader"}, {"errors"})
    check = graph.nodes[1]
    assert check.route({"errors": 0}, {}) == ("SUCCESS", {})
    assert check.route({"errors": False}, {}) == ("WAIT_USER", {})
    target, counts = check.route({"errors": 1}, {})
    assert target == "read"
    assert check.route({"errors": 1}, counts)[0] == "INCOMPLETE"


def test_plan_references_and_capability_limits():
    first = dict(key="read", agent="reader", goal="读取日志", depends=[], evidence="log", acceptance="found")
    second = dict(key="check", agent="reviewer", goal="审核", depends=["read"], evidence="report", acceptance="checked")
    catalog = {"reader": {("log", "found")}, "reviewer": {("report", "checked")}}

    def accept(step):
        return TaskPlan.model_validate({"steps": [second, step]}).ordered(catalog, {"found", "checked"}, 2)

    assert [s.key for s in accept(first)] == ["read", "check"]
    with pytest.raises(ValueError, match="CYCLIC"):
        accept(dict(first, depends=["check"]))
    with pytest.raises(ValueError, match="UNAUTHORIZED"):
        accept(dict(first, agent="admin"))
    with pytest.raises(ValueError, match="extra_forbidden"):
        accept(dict(first, runtime="external"))
    with pytest.raises(ValueError, match="INVALID_DEPENDENCY"):
        accept(dict(first, depends=["external"]))
    with pytest.raises(ValueError, match="UNAUTHORIZED"):
        accept(dict(first, evidence="untrusted"))
