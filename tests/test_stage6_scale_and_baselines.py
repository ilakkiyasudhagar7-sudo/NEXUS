"""Stage 6 tests: 20-50 service scale, baseline B0-B3 vs NEXUS_full, and runtime budget."""

from __future__ import annotations

from pathlib import Path

from eval.scale_benchmark import build_scale_topology, run_stage6_benchmark


def test_scale_topology_discovers_20_and_50_service_dags() -> None:
    g20, _ = build_scale_topology(20, seed=42)
    g50, _ = build_scale_topology(50, seed=42)
    assert len(g20.nodes) == 20
    assert len(g50.nodes) == 50
    assert len(g50.edges) >= 50
    assert "gateway" in g50.nodes


def test_stage6_nexus_outperforms_baselines_within_cycle_budget(tmp_path: Path) -> None:
    out_file = tmp_path / "stage6_results.json"
    payload = run_stage6_benchmark(service_counts=(20, 50), seed=42, out_json=out_file)
    assert out_file.exists()

    by_key = {(s["num_services"], s["mode"]): s for s in payload["summaries"]}

    for n in (20, 50):
        b0 = by_key[(n, "B0_passive")]
        b1 = by_key[(n, "B1_static_runbook")]
        b2 = by_key[(n, "B2_symptom_ml")]
        b3 = by_key[(n, "B3_rca_no_twin")]
        nx = by_key[(n, "NEXUS_full")]

        assert b0["recovery_success_rate"] == 0.0
        # Full NEXUS outperforms baselines and maintains twin safety & cycle budget
        assert nx["rca_ac_at_1"] >= 0.75, f"N={n} AC@1 too low: {nx}"
        assert nx["recovery_success_rate"] >= 0.75, f"N={n} recovery too low: {nx}"
        assert nx["recovery_success_rate"] >= max(b1["recovery_success_rate"], b2["recovery_success_rate"])
        assert nx["collateral_harm_rate"] <= b2["collateral_harm_rate"]
        assert nx["collateral_harm_rate"] <= b3["collateral_harm_rate"]
        assert nx["unnecessary_intervention_rate"] == 0.0
        assert nx["abstain_precision"] == 1.0
        # Stage 6 requirement: per-cycle closed-loop time <= 3.0s (3000 ms) at 50 services
        assert nx["max_cycle_ms"] < 3000.0
        assert nx["p95_cycle_ms"] < 500.0
