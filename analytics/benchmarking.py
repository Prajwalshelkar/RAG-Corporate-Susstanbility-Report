"""
Sustainability MMKG-RAG: Cross-Company Benchmarking Analytics

Allows comparing sustainability performance (KPIs, targets, emissions)
across multiple reports or companies.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Optional

from mmkg.graph_builder import GraphBackend
from mmkg.ontology import EntityType

logger = logging.getLogger(__name__)


def _extract_numeric_value(val_entity) -> Optional[float]:
    """
    Extract a real numeric KPI value from a KPIValue/ActualValue entity,
    ignoring fiscal-year labels (FY23, 2024), component IDs (T1, P1),
    scope numbers (Scope 1/2/3), and chemical formulas (CO2).
    """
    # Skip mock fallback placeholder values
    if getattr(val_entity, "model_name", "") == "mock" or val_entity.name == "1200000":
        return None

    # 1. Check structured properties first
    props = getattr(val_entity, "properties", None) or {}
    for key in ("value", "numeric_value", "amount", "actual_value"):
        if key in props and props[key] is not None:
            try:
                return float(str(props[key]).replace(",", ""))
            except (ValueError, TypeError):
                pass

    # 2. Parse from name, then fallback to description
    for raw_text in (val_entity.name or "", val_entity.description or ""):
        if not raw_text:
            continue
        cleaned = raw_text
        # Remove fiscal years (FY23, FY 2024), scopes (Scope 1), component IDs (T1, P2), and CO2
        cleaned = re.sub(r"\bFY\s*\d{2,4}(?:-\d{2,4})?\b", " ", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\bScope\s*[123]\b", " ", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\b(?:page|pg)\s*\d+\b", " ", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\b(?:T|P|IM|CH|CAP)\d+\b", " ", cleaned)
        cleaned = re.sub(r"\bCO2e?\b", " ", cleaned, flags=re.IGNORECASE)
        # Remove standalone 4-digit calendar years (e.g., 2023, 2024) when other text is present
        cleaned = re.sub(r"\b(?:19|20)\d{2}\b", " ", cleaned)

        numbers = re.findall(r"[-+]?\d[\d,]*\.?\d*", cleaned)
        if numbers:
            try:
                return float(numbers[0].replace(",", ""))
            except ValueError:
                continue

    return None


@dataclass
class BenchmarkResult:
    """Result of cross-company KPI comparison."""
    kpi_name: str
    companies: dict[str, Any]  # company_name -> value info
    unit: str
    year: int
    variance: float = 0.0

    def to_dict(self) -> dict:
        return {
            "kpi_name": self.kpi_name,
            "companies": self.companies,
            "unit": self.unit,
            "year": self.year,
            "variance": self.variance,
        }


_STOP_WORDS = {"in", "the", "of", "for", "and", "to", "by", "on", "at", "overall", "total", "annual"}


def _canonicalize_kpi_name(name: str) -> str:
    """Map equivalent ESG KPI names across different company reports to a shared label."""
    n = name.lower()
    if "scope 1" in n or "direct emission" in n:
        return "Scope 1 Emissions"
    if "scope 2" in n or "indirect emission" in n:
        return "Scope 2 Emissions"
    if "scope 3" in n or "value chain emission" in n:
        return "Scope 3 Emissions"
    if "nox" in n:
        return "NOx Emissions"
    if "sox" in n:
        return "SOx Emissions"
    if "avoided" in n and "emission" in n:
        return "Avoided Emissions"
    if "ghg" in n or "greenhouse gas" in n or "carbon emission" in n or "co2" in n:
        return "Total GHG Emissions"
    if "energy" in n or ("electricity" in n and "use" in n):
        return "Energy Consumption"
    if "water" in n:
        return "Water Usage"
    if "waste" in n or "electronic item" in n:
        return "Waste Generation"
    if "diversity" in n or "gender" in n or "female" in n:
        return "Diversity & Inclusion"
    if "total employee" in n or "head count" in n or "headcount" in n:
        return "Total Employees"
    if "injury" in n or "safety" in n or "trir" in n:
        return "Employee Safety (Injury Rate)"
    if "training" in n or "e-learning" in n:
        return "Employee Training"
    return name


def _kpi_tokens(name: str) -> set[str]:
    cleaned = re.sub(r"\b(?:19|20)\d{2}\b|\bFY\s*\d{2,4}\b", " ", name.lower(), flags=re.IGNORECASE)
    tokens = set(re.findall(r"[a-z]+", cleaned))
    return tokens - _STOP_WORDS


def _find_similar_group(candidate: str, existing_groups: dict[str, dict], rid: str) -> str:
    """Match a KPI to an existing group from another report if token similarity >= 0.6."""
    if candidate in existing_groups:
        return candidate
    cand_tokens = _kpi_tokens(candidate)
    if len(cand_tokens) < 2:
        return candidate
    best_group = candidate
    best_sim = 0.0
    for group_name, companies_map in existing_groups.items():
        if rid in companies_map:
            continue  # Already has a value for this report
        grp_tokens = _kpi_tokens(group_name)
        if not grp_tokens:
            continue
        sim = len(cand_tokens & grp_tokens) / len(cand_tokens | grp_tokens)
        if sim >= 0.6 and sim > best_sim:
            best_sim = sim
            best_group = group_name
    return best_group


class BenchmarkAnalyzer:
    """Analyzes and compares KPIs across multiple reports."""

    def __init__(self, graph: GraphBackend):
        self.graph = graph

    async def compare_all_kpis(self, report_ids: list[str]) -> list[BenchmarkResult]:
        """
        Compare all available KPIs across multiple reports by fetching real data from the Graph Database.
        """
        results = []
        all_kpis_by_report = {}

        for rid in report_ids:
            kpis = await self.graph.get_entities_by_type(EntityType.KPI.value, rid)
            all_kpis_by_report[rid] = kpis

        grouped_data: dict[str, dict] = {}

        for rid, kpis in all_kpis_by_report.items():
            for k in kpis:
                cat = _canonicalize_kpi_name(k.name)
                cat = _find_similar_group(cat, grouped_data, rid)

                neighbors = await self.graph.get_entity_neighbors(k.id, max_depth=1)
                val_entities = [
                    e for e in neighbors.get("entities", [])
                    if e.type in (EntityType.KPI_VALUE.value, EntityType.ACTUAL_VALUE.value)
                ]

                for val_entity in val_entities:
                    num = _extract_numeric_value(val_entity)
                    if num is not None:
                        if cat not in grouped_data:
                            grouped_data[cat] = {}
                        if rid not in grouped_data[cat]:
                            grouped_data[cat][rid] = {
                                "value": num,
                                "raw": val_entity.name,
                            }
                        break

        for kpi_name, companies_data in grouped_data.items():
            results.append(BenchmarkResult(
                kpi_name=kpi_name,
                companies=companies_data,
                unit="Metric Units",
                year=2024
            ))

        # Sort so KPIs present in multiple reports (side-by-side comparisons) appear at the top
        results.sort(key=lambda r: (-len(r.companies), r.kpi_name.lower()))

        return results
