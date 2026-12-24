"""串行 Workflow 图和 Planner 输出的确定性接纳规则。"""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Key = Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")]
Goal = Annotated[str, Field(min_length=1, max_length=1000, pattern=r"\S")]
Value = str | int | bool
END = {"SUCCESS", "INCOMPLETE", "WAIT_USER"}


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Edge(Contract):
    target: Key
    back_limit: int = Field(default=0, ge=0, le=32)


class Case(Contract):
    value: Value
    edge: Edge


class Node(Contract):
    key: Key
    kind: Literal["verify", "agent"]
    agent: Key | None = None
    fact: Key | None = None
    cases: list[Case] = Field(default_factory=list, max_length=32)
    default: Edge
    approval: bool = False
    tools: list[str] | None = Field(default=None, max_length=34, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def validate_node(self):
        if ((self.kind != "agent" and self.tools is not None) or (self.kind == "agent") != (self.agent is not None) or bool(self.cases) != bool(self.fact)
                or (self.approval and self.kind != "agent")):
            raise ValueError("INVALID_NODE")
        if len({(type(c.value), c.value) for c in self.cases}) != len(self.cases):
            raise ValueError("AMBIGUOUS_BRANCH")
        return self

    def route(self, facts, back_counts):
        value = facts.get(self.fact)
        edge = next((c.edge for c in self.cases
                     if type(value) is type(c.value) and value == c.value), self.default)
        counts = dict(back_counts)
        if edge.back_limit:
            key = f"{self.key}:{edge.target}"
            if counts.get(key, 0) >= edge.back_limit:
                return "INCOMPLETE", counts
            counts[key] = counts.get(key, 0) + 1
        return edge.target, counts


class FixedGraph(Contract):
    # 首项是入口，声明顺序为去掉回边后的拓扑顺序。
    nodes: list[Node] = Field(min_length=1, max_length=64)
    visits: int = Field(ge=1, le=256)

    def validate_catalog(self, agents, facts):
        order = {node.key: i for i, node in enumerate(self.nodes)}
        if len(order) != len(self.nodes) or order.keys() & END or self.visits < len(order):
            raise ValueError("INVALID_GRAPH")
        reachable = {self.nodes[0].key}
        for i, node in enumerate(self.nodes):
            if node.key not in reachable or (node.agent and node.agent not in agents) or (
                    node.fact and node.fact not in facts):
                raise ValueError("INVALID_REFERENCE")
            edges = [node.default, *(c.edge for c in node.cases)]
            if all(e.back_limit for e in edges):
                raise ValueError("NO_FORWARD_EXIT")
            for edge in edges:
                if edge.target not in END and edge.target not in order:
                    raise ValueError("UNKNOWN_TARGET")
                if (order.get(edge.target, len(order)) <= i) != bool(edge.back_limit):
                    raise ValueError("INVALID_BACK_EDGE")
                reachable.add(edge.target)


class PlannedStep(Contract):
    key: Key
    agent: Key
    goal: Goal
    depends: list[Key] = Field(max_length=32)
    evidence: Key
    acceptance: Key


class TaskPlan(Contract):
    steps: list[PlannedStep] = Field(min_length=1, max_length=32)

    def ordered(self, catalog, required, capacity):
        """目录由服务端冻结，每个 Agent 别名只允许指定的证据与验收规则对。"""
        todo = {s.key: s for s in self.steps}
        if len(todo) != len(self.steps) or len(todo) > capacity or not required:
            raise ValueError("INVALID_PLAN_SIZE_OR_GOAL")
        for step in self.steps:
            if ((step.evidence, step.acceptance) not in catalog.get(step.agent, ())
                    or step.acceptance not in required):
                raise ValueError("UNAUTHORIZED_CAPABILITY")
            if len(set(step.depends)) != len(step.depends) or not todo.keys() >= set(step.depends):
                raise ValueError("INVALID_DEPENDENCY")
        if len(self.steps) != len(required) or {s.acceptance for s in self.steps} != set(required):
            raise ValueError("MISSING_ACCEPTANCE")
        result = []
        while todo:
            ready = next((s for s in todo.values() if todo.keys().isdisjoint(s.depends)), None)
            if ready is None:
                raise ValueError("CYCLIC_PLAN")
            result.append(todo.pop(ready.key))
        return result
