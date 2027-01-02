"""Static 13-node DAG_EDGES (12 specialists + Independent Reviewer) & topological validator."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SpecialistSpec:
    agent_code: str
    tier: int
    allowed_tools: frozenset[str]
    skill_name: str | None
    uses_llm: bool
    max_model_calls: int
    max_tool_calls: int
    is_reviewer: bool = False
    is_synthesis: bool = False


DAG_EDGES: dict[str, tuple[tuple[str, bool], ...]] = {
    "portfolio_holdings_analyst": (),
    "valuation_performance_analyst": (),
    "tax_lot_gains_analyst": (),
    "cash_liquidity_analyst": (
        ("portfolio_holdings_analyst", True),
        ("valuation_performance_analyst", False),
    ),
    "market_price_regime_analyst": (),
    "fx_macro_analyst": (),
    "indian_equity_specialist": (
        ("portfolio_holdings_analyst", True),
        ("market_price_regime_analyst", False),
    ),
    "mutual_fund_etf_specialist": (
        ("portfolio_holdings_analyst", True),
        ("tax_lot_gains_analyst", False),
    ),
    "crypto_vda_specialist": (
        ("portfolio_holdings_analyst", True),
        ("tax_lot_gains_analyst", False),
    ),
    "tax_harvesting_strategist": (
        ("tax_lot_gains_analyst", True),
        ("market_price_regime_analyst", True),
    ),
    "portfolio_risk_analyst": (
        ("portfolio_holdings_analyst", True),
        ("valuation_performance_analyst", False),
        ("market_price_regime_analyst", False),
        ("fx_macro_analyst", False),
    ),
    "synthesis_strategist": (
        ("cash_liquidity_analyst", False),
        ("indian_equity_specialist", False),
        ("mutual_fund_etf_specialist", False),
        ("crypto_vda_specialist", False),
        ("tax_harvesting_strategist", False),
        ("portfolio_risk_analyst", True),
    ),
    "independent_reviewer": (("synthesis_strategist", True),),
}

SPECIALIST_SPECS: dict[str, SpecialistSpec] = {
    "portfolio_holdings_analyst": SpecialistSpec(
        agent_code="portfolio_holdings_analyst",
        tier=1,
        allowed_tools=frozenset({"get_portfolio_holdings", "dag_portfolio_breakdown"}),
        skill_name=None,
        uses_llm=False,
        max_model_calls=0,
        max_tool_calls=3,
    ),
    "valuation_performance_analyst": SpecialistSpec(
        agent_code="valuation_performance_analyst",
        tier=1,
        allowed_tools=frozenset({"get_latest_valuation", "get_fx_rate"}),
        skill_name=None,
        uses_llm=False,
        max_model_calls=0,
        max_tool_calls=3,
    ),
    "tax_lot_gains_analyst": SpecialistSpec(
        agent_code="tax_lot_gains_analyst",
        tier=1,
        allowed_tools=frozenset({"get_tax_lots_summary", "dag_tax_aging_and_harvesting"}),
        skill_name=None,
        uses_llm=False,
        max_model_calls=0,
        max_tool_calls=3,
    ),
    "cash_liquidity_analyst": SpecialistSpec(
        agent_code="cash_liquidity_analyst",
        tier=1,
        allowed_tools=frozenset({"get_portfolio_holdings", "get_latest_valuation"}),
        skill_name=None,
        uses_llm=False,
        max_model_calls=0,
        max_tool_calls=2,
    ),
    "market_price_regime_analyst": SpecialistSpec(
        agent_code="market_price_regime_analyst",
        tier=1,
        allowed_tools=frozenset({"get_price_history", "dag_market_regime"}),
        skill_name=None,
        uses_llm=False,
        max_model_calls=0,
        max_tool_calls=3,
    ),
    "fx_macro_analyst": SpecialistSpec(
        agent_code="fx_macro_analyst",
        tier=1,
        allowed_tools=frozenset({"get_fx_rate"}),
        skill_name="macro_india_fx_context",
        uses_llm=False,
        max_model_calls=0,
        max_tool_calls=2,
    ),
    "indian_equity_specialist": SpecialistSpec(
        agent_code="indian_equity_specialist",
        tier=2,
        allowed_tools=frozenset({"dag_portfolio_breakdown"}),
        skill_name="indian_equity_valuation",
        uses_llm=True,
        max_model_calls=2,
        max_tool_calls=2,
    ),
    "mutual_fund_etf_specialist": SpecialistSpec(
        agent_code="mutual_fund_etf_specialist",
        tier=2,
        allowed_tools=frozenset({"get_portfolio_holdings"}),
        skill_name="mutual_fund_direct_vs_regular",
        uses_llm=True,
        max_model_calls=2,
        max_tool_calls=2,
    ),
    "crypto_vda_specialist": SpecialistSpec(
        agent_code="crypto_vda_specialist",
        tier=2,
        allowed_tools=frozenset({"dag_vda_194s_assessment"}),
        skill_name="crypto_vda_tax_risk",
        uses_llm=True,
        max_model_calls=2,
        max_tool_calls=2,
    ),
    "tax_harvesting_strategist": SpecialistSpec(
        agent_code="tax_harvesting_strategist",
        tier=2,
        allowed_tools=frozenset({"dag_tax_aging_and_harvesting"}),
        skill_name="indian_capital_gains_awareness",
        uses_llm=True,
        max_model_calls=2,
        max_tool_calls=2,
    ),
    "portfolio_risk_analyst": SpecialistSpec(
        agent_code="portfolio_risk_analyst",
        tier=2,
        allowed_tools=frozenset({"dag_portfolio_breakdown"}),
        skill_name="portfolio_risk_concentration",
        uses_llm=True,
        max_model_calls=2,
        max_tool_calls=2,
    ),
    "synthesis_strategist": SpecialistSpec(
        agent_code="synthesis_strategist",
        tier=2,
        allowed_tools=frozenset(),
        skill_name=None,
        uses_llm=True,
        max_model_calls=2,
        max_tool_calls=2,
        is_synthesis=True,
    ),
    "independent_reviewer": SpecialistSpec(
        agent_code="independent_reviewer",
        tier=3,
        allowed_tools=frozenset(),
        skill_name=None,
        uses_llm=True,
        max_model_calls=2,
        max_tool_calls=2,
        is_reviewer=True,
    ),
}


def validate_dag_topology(
    edges: dict[str, tuple[tuple[str, bool], ...]] = DAG_EDGES,
    specs: dict[str, SpecialistSpec] = SPECIALIST_SPECS,
) -> list[str]:
    """Validate acyclic DAG structure and return topological execution order."""
    if set(edges.keys()) != set(specs.keys()):
        raise ValueError("DAG_EDGES keys must match SPECIALIST_SPECS keys exactly.")

    in_degree: dict[str, int] = {node: 0 for node in edges}
    dependents: dict[str, list[str]] = {node: [] for node in edges}

    for node, deps in edges.items():
        seen_deps: set[str] = set()
        for up_node, _required in deps:
            if up_node == node:
                raise ValueError(f"Self-dependency forbidden on node {node!r}.")
            if up_node not in edges:
                raise ValueError(f"Unknown upstream dependency {up_node!r} on {node!r}.")
            if up_node in seen_deps:
                raise ValueError(f"Duplicate dependency {up_node!r} on {node!r}.")
            seen_deps.add(up_node)
            in_degree[node] += 1
            dependents[up_node].append(node)

    queue = sorted([n for n, deg in in_degree.items() if deg == 0])
    order: list[str] = []
    while queue:
        curr = queue.pop(0)
        order.append(curr)
        for nxt in sorted(dependents[curr]):
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if len(order) != len(edges):
        raise ValueError("Cycle detected in Phase C specialist DAG.")
    return order


TOPOLOGICAL_ORDER: tuple[str, ...] = tuple(validate_dag_topology())
