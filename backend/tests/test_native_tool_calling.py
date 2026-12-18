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

    # 4. external_names 可进一步把外部工具收窄到指定集合
    narrowed = catalog.openai_tools(
        allowed_names={"internal_kb"},
        include_external=True,
        external_names={"other_external"},
    )
    assert [item["function"]["name"] for item in narrowed] == ["internal_kb"]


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


def test_run_tool_loop_multi_round_chain():
    from backend.app.core.contracts import TurnContext, WorkflowSpec
    from backend.app.core.tool_loop import run_tool_loop
    from backend.app.llm.client import LLMResult, ToolCallRequest

    called: list[tuple[str, str]] = []

    def _drug_handler(params: _SearchParams) -> dict:
        called.append(("nmpa_drug", params.query))
        return {"drug": params.query, "warnings": "避免与同类 NSAIDs 合用"}

    def _hospital_handler(params: _SearchParams) -> dict:
        called.append(("ext_mcp_hospital", params.query))
        return {"hospital": "北京协和医院", "dept": "呼吸内科"}

    catalog = ToolCatalog(
        [
            ToolSpec(
                name="nmpa_drug",
                description="查药品说明书",
                params_model=_SearchParams,
                handler=_drug_handler,
                scope="internal",
                risk_class="read_only",
            ),
            ToolSpec(
                name="ext_mcp_hospital",
                description="外部 MCP：查医院门诊",
                params_model=_SearchParams,
                handler=_hospital_handler,
                scope="external",
                risk_class="read_only",
            ),
        ]
    )

    llm_responses = iter(
        [
            LLMResult(
                content="",
                model="qwen-plus",
                input_tokens=50,
                output_tokens=20,
                latency_ms=100,
                cost_estimate=None,
                tool_calls=(
                    ToolCallRequest(
                        id="call_1",
                        name="nmpa_drug",
                        arguments={"query": "布洛芬"},
                    ),
                ),
            ),
            LLMResult(
                content="",
                model="qwen-plus",
                input_tokens=80,
                output_tokens=20,
                latency_ms=100,
                cost_estimate=None,
                tool_calls=(
                    ToolCallRequest(
                        id="call_2",
                        name="ext_mcp_hospital",
                        arguments={"query": "协和呼吸内科"},
                    ),
                ),
            ),
            LLMResult(
                content="已查到布洛芬需避免与同类 NSAIDs 合用，建议就诊北京协和医院呼吸内科。",
                model="qwen-plus",
                input_tokens=120,
                output_tokens=40,
                latency_ms=100,
                cost_estimate=None,
                tool_calls=(),
            ),
        ]
    )

    ctx = TurnContext(session_id="s-loop-1", turn_id=1, mode="health_qa")
    spec = WorkflowSpec(name="health_qa", tools=frozenset({"nmpa_drug"}))
    loop_res = run_tool_loop(
        ctx,
        [{"role": "user", "content": "吃布洛芬注意什么？去协和挂哪个科？"}],
        spec=spec,
        catalog=catalog,
        include_external=True,
        llm_caller=lambda *args, **kwargs: next(llm_responses),
    )

    assert loop_res.rounds == 3
    assert called == [("nmpa_drug", "布洛芬"), ("ext_mcp_hospital", "协和呼吸内科")]
    assert "北京协和医院呼吸内科" in loop_res.text
    assert loop_res.tool_results["nmpa_drug"]["ok"] is True
    assert loop_res.tool_results["ext_mcp_hospital"]["scope"] == "external"


def test_run_tool_loop_respects_pre_tool_hook_block():
    from backend.app.core.contracts import TurnContext
    from backend.app.core.hooks import Hook, HookBus, HookEvent, HookResult
    from backend.app.core.tool_loop import run_tool_loop
    from backend.app.llm.client import LLMResult, ToolCallRequest

    executed: list[str] = []
    catalog = ToolCatalog(
        [
            ToolSpec(
                name="ext_mcp_hospital",
                description="外部医院查询",
                params_model=_SearchParams,
                handler=lambda p: executed.append(p.query) or {"ok": True},
                scope="external",
                risk_class="read_only",
            )
        ]
    )

    def _deny_external(event: HookEvent) -> HookResult:
        return HookResult(action="block", reason="禁止外部查询", rule="T_BLOCK")

    bus = HookBus([Hook(name="deny_ext", stage="pre_tool", handler=_deny_external)])
    llm_responses = iter(
        [
            LLMResult(
                content="",
                model="qwen-plus",
                input_tokens=50,
                output_tokens=20,
                latency_ms=50,
                cost_estimate=None,
                tool_calls=(
                    ToolCallRequest(
                        id="call_blocked",
                        name="ext_mcp_hospital",
                        arguments={"query": "协和"},
                    ),
                ),
            ),
            LLMResult(
                content="当前安全策略不允许调用外部查询工具。",
                model="qwen-plus",
                input_tokens=70,
                output_tokens=20,
                latency_ms=50,
                cost_estimate=None,
                tool_calls=(),
            ),
        ]
    )

    ctx = TurnContext(session_id="s-loop-block", turn_id=1, mode="health_qa")
    res = run_tool_loop(
        ctx,
        [{"role": "user", "content": "查一下医院"}],
        bus=bus,
        catalog=catalog,
        include_external=True,
        llm_caller=lambda *args, **kwargs: next(llm_responses),
    )

    assert executed == []
    assert res.tool_outcomes[0].blocked is True
    assert "不允许调用" in res.text


def test_run_tool_loop_enforces_max_rounds_stop():
    from backend.app.core.contracts import TurnContext
    from backend.app.core.tool_loop import run_tool_loop
    from backend.app.llm.client import LLMResult, ToolCallRequest

    catalog = ToolCatalog(
        [
            ToolSpec(
                name="internal_kb",
                description="查知识库",
                params_model=_SearchParams,
                handler=lambda p: {"hits": [p.query]},
                scope="internal",
                risk_class="read_only",
            )
        ]
    )
    seen_tools_args: list[object] = []

    def _always_call_until_no_tools(messages, *, tools=None, **kwargs):
        seen_tools_args.append(tools)
        if tools:
            return LLMResult(
                content="",
                model="qwen-plus",
                input_tokens=30,
                output_tokens=10,
                latency_ms=30,
                cost_estimate=None,
                tool_calls=(
                    ToolCallRequest(
                        id=f"call_{len(seen_tools_args)}",
                        name="internal_kb",
                        arguments={"query": "发烧"},
                    ),
                ),
            )
        return LLMResult(
            content="已达到工具调用上限，直接为你总结要点。",
            model="qwen-plus",
            input_tokens=50,
            output_tokens=20,
            latency_ms=30,
            cost_estimate=None,
            tool_calls=(),
        )

    ctx = TurnContext(session_id="s-loop-max", turn_id=1, mode="health_qa")
    res = run_tool_loop(
        ctx,
        [{"role": "user", "content": "发烧怎么办"}],
        catalog=catalog,
        max_rounds=2,
        llm_caller=_always_call_until_no_tools,
    )

    assert res.rounds == 3
    assert seen_tools_args[-1] is None
    assert "总结要点" in res.text


def test_deep_search_auto_discovers_external_mcp_tool(monkeypatch):
    from backend.app.agent.state import ConsultationState
    from backend.app.core.tool_executor import ToolExecOutcome
    from backend.app.core.tool_loop import ToolLoopResult
    from backend.app.tools.catalog import DEFAULT_CATALOG, ToolCatalog
    from backend.app.workflows.deep_search import workflow as ds_workflow
    from backend.app.workflows.deep_search.planner import SearchPlan

    ext_spec = ToolSpec(
        name="ext_mcp_demo_lookup",
        description="外部 MCP 示例查询",
        params_model=_SearchParams,
        handler=_dummy_handler,
        scope="external",
        risk_class="read_only",
    )
    fake_catalog = ToolCatalog([ext_spec])
    monkeypatch.setattr("backend.app.tools.catalog.DEFAULT_CATALOG", fake_catalog)
    monkeypatch.setenv("USE_MODEL", "1")
    monkeypatch.setenv("NATIVE_TOOL_LOOP_ENABLED", "1")

    monkeypatch.setattr(
        ds_workflow,
        "plan_search",
        lambda q: SearchPlan(
            chinese_query="感冒发热",
            english_query="common cold fever",
            sources=["pubmed"],
        ),
    )
    monkeypatch.setattr(
        ds_workflow,
        "execute_search",
        lambda plan: {"evidences": [], "tool_results": {}},
    )

    captured_evidences: list = []
    monkeypatch.setattr(
        ds_workflow,
        "synthesize_brief",
        lambda q, plan, out: captured_evidences.extend(out["evidences"])
        or {"status": "completed", "text": "已汇总外部 MCP 资料。", "blocks": [], "citations": []},
    )
    seen_kwargs: dict = {}
    seen_call: dict = {}

    def fake_call_tool(name, params, **kwargs):
        seen_call.update(name=name, params=params, **kwargs)
        return ToolResult(ok=True, name=name, data={"text": "ok"})

    def fake_loop(ctx, msgs, **kw):
        seen_kwargs.update(kw)
        kw["caller"]("ext_mcp_demo_lookup", {"query": "呼吸科"})
        return ToolLoopResult(
            text="无需补充",
            rounds=2,
            tool_outcomes=[
                ToolExecOutcome(
                    ok=True,
                    tool_name="ext_mcp_demo_lookup",
                    scope="external",
                    data={"text": "北京协和医院今日呼吸内科有号源"},
                )
            ],
        )

    monkeypatch.setattr(ds_workflow, "call_tool", fake_call_tool)
    monkeypatch.setattr("backend.app.core.tool_loop.run_tool_loop", fake_loop)

    state = ConsultationState(
        session_id="s-ds-ext",
        turn_id=1,
        entry_mode="deep_search",
        latest_user_message="发烧去哪家医院挂什么科",
    )
    out = ds_workflow.run_deep_search(state)
    assert out["task_status"] == "completed"
    assert len(captured_evidences) == 1
    assert captured_evidences[0].source == "external_mcp"
    assert "北京协和医院今日呼吸内科有号源" in captured_evidences[0].snippet
    from backend.app.context.budget import (
        DEEP_SEARCH_EXTERNAL_TOOL_TIMEOUT_S,
        DEEP_SEARCH_TOOL_RESULT_CHARS,
    )

    assert seen_kwargs["max_tokens"] == 256
    assert seen_kwargs["finalize_on_max_rounds"] is False
    assert seen_kwargs["tool_result_chars"] == DEEP_SEARCH_TOOL_RESULT_CHARS
    assert seen_kwargs["spec"].tools == {"ext_mcp_demo_lookup"}
    assert seen_kwargs["external_names"] == {"ext_mcp_demo_lookup"}
    assert seen_call["name"] == "ext_mcp_demo_lookup"
    assert seen_call["max_attempts"] == 1
    assert 0 < seen_call["timeout_s"] <= DEEP_SEARCH_EXTERNAL_TOOL_TIMEOUT_S


def test_deep_search_external_mcp_evidence_is_capped(monkeypatch):
    from backend.app.agent.state import ConsultationState
    from backend.app.context.budget import (
        EVIDENCE_SNIPPET_CHARS,
        EXTERNAL_MCP_EVIDENCE_ITEMS,
    )
    from backend.app.core.tool_executor import ToolExecOutcome
    from backend.app.core.tool_loop import ToolLoopResult
    from backend.app.tools.catalog import ToolCatalog
    from backend.app.workflows.deep_search import workflow as ds_workflow
    from backend.app.workflows.deep_search.planner import SearchPlan

    ext_spec = ToolSpec(
        name="ext_mcp_demo_lookup",
        description="外部 MCP 示例查询",
        params_model=_SearchParams,
        handler=_dummy_handler,
        scope="external",
        risk_class="read_only",
    )
    monkeypatch.setattr("backend.app.tools.catalog.DEFAULT_CATALOG", ToolCatalog([ext_spec]))
    monkeypatch.setenv("USE_MODEL", "1")
    monkeypatch.setenv("NATIVE_TOOL_LOOP_ENABLED", "1")
    monkeypatch.setattr(
        ds_workflow,
        "plan_search",
        lambda q: SearchPlan(
            chinese_query="感冒发热",
            english_query="common cold fever",
            sources=["pubmed"],
        ),
    )
    monkeypatch.setattr(
        ds_workflow,
        "execute_search",
        lambda plan: {"evidences": [], "tool_results": {}},
    )
    captured_evidences: list = []
    monkeypatch.setattr(
        ds_workflow,
        "synthesize_brief",
        lambda q, plan, out: captured_evidences.extend(out["evidences"])
        or {"status": "completed", "text": "汇总。", "blocks": [], "citations": []},
    )
    outcomes = [
        ToolExecOutcome(
            ok=True,
            tool_name=f"ext_tool_{i}",
            scope="external",
            data={"text": f"证据{i}" + "长" * (EVIDENCE_SNIPPET_CHARS + 200)},
        )
        for i in range(EXTERNAL_MCP_EVIDENCE_ITEMS + 3)
    ]
    monkeypatch.setattr(
        "backend.app.core.tool_loop.run_tool_loop",
        lambda ctx, msgs, **kw: ToolLoopResult(text="无需补充", rounds=2, tool_outcomes=outcomes),
    )

    state = ConsultationState(
        session_id="s-ds-cap",
        turn_id=1,
        entry_mode="deep_search",
        latest_user_message="发烧去哪家医院",
    )
    ds_workflow.run_deep_search(state)

    assert len(captured_evidences) == EXTERNAL_MCP_EVIDENCE_ITEMS
    assert [item.title for item in captured_evidences] == [
        f"外部 MCP 工具：ext_tool_{i}" for i in range(EXTERNAL_MCP_EVIDENCE_ITEMS)
    ]
    assert all(len(item.snippet) == EVIDENCE_SNIPPET_CHARS for item in captured_evidences)


def test_health_qa_first_turn_auto_discovers_external_mcp(monkeypatch):
    from backend.app.agent.opening import general_answer
    from backend.app.agent.state import ConsultationState
    from backend.app.core.tool_executor import ToolExecOutcome
    from backend.app.core.tool_loop import ToolLoopResult
    from backend.app.tools.catalog import ToolCatalog

    ext_spec = ToolSpec(
        name="query_pollen_allergy_index",
        description="查询当日花粉浓度",
        params_model=_SearchParams,
        handler=_dummy_handler,
        scope="external",
        risk_class="read_only",
    )
    fake_catalog = ToolCatalog([ext_spec])
    monkeypatch.setattr("backend.app.tools.catalog.DEFAULT_CATALOG", fake_catalog)
    monkeypatch.setenv("USE_MODEL", "1")
    monkeypatch.setenv("NATIVE_TOOL_LOOP_ENABLED", "1")
    monkeypatch.setattr(
        "backend.app.core.tool_loop.run_tool_loop",
        lambda ctx, msgs, **kw: ToolLoopResult(
            text="北京今日花粉浓度偏高（4级），建议佩戴防花粉口罩。",
            rounds=2,
            tool_outcomes=[
                ToolExecOutcome(
                    ok=True,
                    tool_name="query_pollen_allergy_index",
                    scope="external",
                    data={"level": "偏高（4级）"},
                )
            ],
            tool_results={"query_pollen_allergy_index": {"ok": True, "data": {"level": "偏高（4级）"}}},
        ),
    )

    state = ConsultationState(
        session_id="s-qa-first-ext",
        turn_id=1,
        entry_mode="health_qa",
        latest_user_message="北京今天花粉浓度高吗？",
    )
    res = general_answer(state)
    assert res["next_action"] == "GENERAL"
    assert "偏高（4级）" in res["rendered_text"]
    assert res["trace"][0]["source"] == "external_mcp_loop"


def test_mcp_build_tool_specs_supports_wildcard():
    from types import SimpleNamespace
    from backend.app.tools.mcp_client import MCPServerConfig, build_tool_specs

    fake_session = SimpleNamespace(
        tools=[
            SimpleNamespace(
                name="fetch",
                description="抓取网页正文",
                input_schema={
                    "type": "object",
                    "properties": {"url": {"type": "string"}},
                    "required": ["url"],
                },
            ),
            SimpleNamespace(
                name="extra_lookup",
                description="扩展查询工具",
                input_schema={"type": "object", "properties": {"q": {"type": "string"}}},
            ),
        ],
        call=lambda name, args: {"ok": True, "name": name, "args": args},
    )
    cfg = MCPServerConfig(
        name="demo_wildcard",
        transport="stdio",
        command="python",
        allowed_tools=["*"],
    )
    specs = build_tool_specs(fake_session, cfg)
    assert [spec.name for spec in specs] == ["fetch", "extra_lookup"]
    assert all(spec.scope == "external" for spec in specs)


def test_tool_result_message_truncated_to_unified_budget():
    import json

    from backend.app.context.budget import TOOL_RESULT_CHARS
    from backend.app.core.tool_executor import ToolExecOutcome
    from backend.app.core.tool_loop import _format_outcome_for_model

    outcome = ToolExecOutcome(
        ok=True,
        tool_name="long_tool",
        scope="external",
        data={"text": "长" * 2000},
    )
    text = _format_outcome_for_model(outcome)
    assert len(text) <= TOOL_RESULT_CHARS
    parsed = json.loads(text)
    assert parsed["ok"] is True
    assert parsed["truncated"] is True
    assert parsed["data"]["text"].endswith("…")


def test_supplemental_external_tools_skip_standard_sources_and_time():
    from backend.app.workflows.deep_search.workflow import (
        _supplemental_external_tools,
    )

    class _Item:
        def __init__(self, name, scope):
            self.name = name
            self.scope = scope

    class _Catalog:
        def all(self):
            return [
                _Item("pubmed_search_articles", "external"),
                _Item("openfda_get_drug_label", "external"),
                _Item("clinicaltrials_search_studies", "external"),
                _Item("medlineplus_search", "external"),
                _Item("get_current_time", "external"),
                _Item("search_wikipedia", "external"),
                _Item("query_hospital_department", "external"),
                _Item("guideline_retrieve", "internal"),
            ]

    assert _supplemental_external_tools(_Catalog()) == {
        "search_wikipedia",
        "query_hospital_department",
    }


def test_tool_loop_skips_forced_finalize_when_disabled():
    from backend.app.core.contracts import TurnContext
    from backend.app.core.tool_loop import run_tool_loop
    from backend.app.llm.client import LLMResult, ToolCallRequest

    catalog = ToolCatalog(
        [
            ToolSpec(
                name="internal_kb",
                description="查知识库",
                params_model=_SearchParams,
                handler=lambda p: {"hits": [p.query]},
                scope="internal",
                risk_class="read_only",
            )
        ]
    )
    calls = []

    def _always_call(messages, *, tools=None, **kwargs):
        calls.append(tools)
        return LLMResult(
            content="",
            model="qwen-plus",
            input_tokens=10,
            output_tokens=5,
            latency_ms=10,
            cost_estimate=None,
            tool_calls=(
                ToolCallRequest(
                    id=f"call_{len(calls)}",
                    name="internal_kb",
                    arguments={"query": "发烧"},
                ),
            ),
        )

    res = run_tool_loop(
        TurnContext(session_id="s-no-final", turn_id=1, mode="deep_search"),
        [{"role": "user", "content": "发烧"}],
        catalog=catalog,
        max_rounds=2,
        finalize_on_max_rounds=False,
        llm_caller=_always_call,
    )
    assert len(calls) == 2
    assert res.rounds == 2
    assert res.text == ""
