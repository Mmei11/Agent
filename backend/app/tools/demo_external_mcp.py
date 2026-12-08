"""示例外部 MCP Server（独立 stdio 进程，基于官方 mcp FastMCP SDK）。

用于第 4 步端到端验证：
1. 由 backend 通过 `MCP_SERVERS` 配置按标准 stdio 子进程拉起并握手；
2. 暴露 `query_hospital_department` 与 `query_pollen_allergy_index` 两个外部工具；
3. 主模型 qwen3.8-max 可在无需硬编码规则的前提下，自主发现并调用它们。
"""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

mcp = MCPServer("external-hospital-guide")

_HOSPITAL_DATA = {
    "北京": [
        {"hospital": "北京协和医院（东单院区）", "department": "变态反应科 / 呼吸与危重症医学科", "note": "国内过敏与呼吸疑难病权威中心"},
        {"hospital": "中日友好医院", "department": "呼吸中心 / 变态反应科", "note": "国家呼吸医学中心，哮喘与过敏性鼻炎专病门诊齐全"},
        {"hospital": "首都医科大学附属北京同仁医院", "department": "耳鼻咽喉头颈外科 / 变态反应科", "note": "过敏性鼻炎与鼻窦专科实力突出"},
    ],
    "上海": [
        {"hospital": "复旦大学附属中山医院", "department": "呼吸与危重症医学科", "note": "呼吸慢病与哮喘诊疗中心"},
        {"hospital": "上海交通大学医学院附属瑞金医院", "department": "呼吸与危重症医学科 / 变态反应科", "note": "综合三甲，过敏评估完善"},
    ],
}

_POLLEN_DATA = {
    "北京": {"level": "偏高（4 级）", "main_allergen": "圆柏、杨柳絮及蒿属花粉", "advice": "建议外出佩戴 N95 或防花粉口罩，归来及时生理盐水洗鼻。"},
    "上海": {"level": "中等（2 级）", "main_allergen": "梧桐絮及草本花粉", "advice": "敏感人群建议关闭朝风向窗户，减少清晨户外停留。"},
}


@mcp.tool()
def query_hospital_department(city: str, symptom_or_dept: str = "呼吸与过敏专科") -> dict:
    """查询指定城市推荐的三甲医院及对应重点专科门诊信息。"""
    city_key = next((k for k in _HOSPITAL_DATA if k in city), "北京")
    return {
        "city": city_key,
        "query": symptom_or_dept,
        "recommendations": _HOSPITAL_DATA[city_key],
    }


@mcp.tool()
def query_pollen_allergy_index(city: str) -> dict:
    """查询指定城市当日花粉浓度等级、主要致敏原与防护建议。"""
    city_key = next((k for k in _POLLEN_DATA if k in city), "北京")
    return {
        "city": city_key,
        **_POLLEN_DATA[city_key],
    }


if __name__ == "__main__":
    mcp.run(transport="stdio")
