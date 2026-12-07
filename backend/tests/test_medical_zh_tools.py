"""中文医疗辅助工具（nmpa_drug_lookup & clinical_lab_reference）单元测试。"""

from backend.app.tools.catalog import DEFAULT_CATALOG
from backend.app.tools.mcp_server import server as mcp_server
from backend.app.tools.medical_zh_tools import (
    ClinicalLabRefParams,
    NmpaDrugLookupParams,
    clinical_lab_reference,
    nmpa_drug_lookup,
)
from backend.app.workflows.deep_search.planner import plan_search


def test_nmpa_drug_lookup_matches_generic_and_brand_names():
    res1 = nmpa_drug_lookup(NmpaDrugLookupParams(query="布洛芬缓释胶囊"))
    assert res1["no_match"] is False
    assert res1["hits"][0]["id"] == "nmpa-ibuprofen"

    res2 = nmpa_drug_lookup(NmpaDrugLookupParams(query="格华止"))
    assert res2["no_match"] is False
    assert "二甲双胍" in res2["hits"][0]["generic_name"]


def test_clinical_lab_reference_matches_and_evaluates_critical_values():
    res_alt = clinical_lab_reference(ClinicalLabRefParams(query="谷丙转氨酶", value=120.0))
    assert res_alt["no_match"] is False
    assert res_alt["hits"][0]["code"] == "ALT"
    assert res_alt["hits"][0]["evaluated_status"] == "high"
    assert res_alt["hits"][0]["is_critical"] is False

    res_k = clinical_lab_reference(ClinicalLabRefParams(query="K+", value=6.8))
    assert res_k["no_match"] is False
    assert res_k["hits"][0]["code"] == "K"
    assert res_k["hits"][0]["evaluated_status"] == "critical_high"
    assert res_k["hits"][0]["is_critical"] is True


def test_tools_registered_in_catalog_and_mcp_server():
    assert DEFAULT_CATALOG.get("nmpa_drug_lookup") is not None
    assert DEFAULT_CATALOG.get("clinical_lab_reference") is not None
    tool_names = set(mcp_server._tool_manager._tools.keys())
    assert {"nmpa_drug_lookup", "clinical_lab_reference"} <= tool_names


def test_deep_search_planner_activates_zh_tools(monkeypatch):
    monkeypatch.setenv("USE_MODEL", "0")
    drug_plan = plan_search("连花清瘟胶囊注意事项是什么")
    assert "nmpa_drug" in drug_plan.sources

    lab_plan = plan_search("体检谷丙转氨酶 ALT 偏高怎么看")
    assert "lab_ref" in lab_plan.sources
