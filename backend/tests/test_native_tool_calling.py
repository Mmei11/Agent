"""第 1 步单元测试：ToolCatalog.openai_tools 导出与 llm.client.chat_with_tools。"""

from __future__ import annotations

from types import SimpleNamespace

from pydantic import BaseModel, ConfigDict, Field

from backend.app.llm.client import chat_with_tools
from backend.app.tools.catalog import ToolCatalog
from backend.app.tools.contract import ToolResult, ToolSpec


class _SearchParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(description="搜索关键词")


class _HiddenParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str


def _dummy_handler(params: BaseModel) -> ToolResult:
    return ToolResult(ok=True, data={})


def test_tool_catalog_exports_openai_tools_with_external_mcp_filter():
    catalog = ToolCatalog(
        [
            ToolSpec(
                name="internal_kb",
                description="内部医学知识库检索",
                params_model=_SearchParams,
                handler=_dummy_handler,
                scope="internal",
                risk_class="read_only",
            ),
            ToolSpec(
                name="hidden_write",
                description="不可自动调用的敏感工具",
                params_model=_HiddenParams,
                handler=_dummy_handler,
                scope="internal",
                risk_class="write",
            ),
            ToolSpec(
                name="ext_mcp_hospital",
                description="外部 MCP：查询附近三甲医院门诊信息",
                params_model=_SearchParams,
                handler=_dummy_handler,
                scope="external",
                risk_class="read_only",
            ),
        ]
    )

    # 1. 不传白名单：所有 auto_callable=True 的工具（内部 + 外部 MCP）都会导出
    all_tools = catalog.openai_tools()
    names = [item["function"]["name"] for item in all_tools]
    assert names == ["ext_mcp_hospital", "internal_kb"]
    assert "hidden_write" not in names
    assert all_tools[0]["type"] == "function"
    assert "query" in all_tools[0]["function"]["parameters"]["properties"]

    # 2. 传白名单但未放开外部工具：只导出白名单里的 internal_kb
    only_whitelist = catalog.openai_tools(allowed_names={"internal_kb"}, include_external=False)
    assert [item["function"]["name"] for item in only_whitelist] == ["internal_kb"]

    # 3. 传白名单且放开外部 MCP 工具（include_external=True）：新接的外部 MCP 自动可见
    with_external = catalog.openai_tools(allowed_names={"internal_kb"}, include_external=True)
    assert [item["function"]["name"] for item in with_external] == [
        "ext_mcp_hospital",
        "internal_kb",
    ]


def test_chat_with_tools_parses_native_tool_calls():
    captured_kwargs: list[dict] = []

    class _FakeCompletions:
        def create(self, **kwargs):
            captured_kwargs.append(kwargs)
            return SimpleNamespace(
                model="qwen-plus",
                usage=SimpleNamespace(prompt_tokens=120, completion_tokens=25),
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="",
                            tool_calls=[
                                SimpleNamespace(
                                    id="call_abc123",
                                    function=SimpleNamespace(
                                        name="ext_mcp_hospital",
                                        arguments='{"query": "北京协和医院 呼吸内科"}',
                                    ),
                                )
                            ],
                        )
                    )
                ],
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    tools = [
        {
            "type": "function",
            "function": {
                "name": "ext_mcp_hospital",
                "description": "查询医院门诊",
                "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
            },
        }
    ]
    result = chat_with_tools(
        [{"role": "user", "content": "帮我查协和医院呼吸内科"}],
        tools=tools,
        client=fake_client,
    )

    assert captured_kwargs[0]["tools"] == tools
    assert captured_kwargs[0]["tool_choice"] == "auto"
    assert len(result.tool_calls) == 1
    assert result.tool_calls[0].id == "call_abc123"
    assert result.tool_calls[0].name == "ext_mcp_hospital"
    assert result.tool_calls[0].arguments == {"query": "北京协和医院 呼吸内科"}
