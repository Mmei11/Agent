"""Phase D：图内技能路由节点。

general_route 判定为医疗后进入本节点：
- 首次进入时按消息路由技能，之后保持 sticky；
- 用技能 manifest 的 required_fields 重算 missing_fields；
- SKILL.md 不在这里读取，followup/decision 通过 skill_for 按需加载。
"""

from backend.app.agent.intake import compute_missing
from backend.app.agent.state import ConsultationState
from backend.app.observability import current_trace
from backend.app.skills.registry import DEFAULT_NAME, load_skill
from backend.app.skills.router import route, route_rule


def suggested_skill_name(
    state: ConsultationState, *, use_model: bool = True
) -> tuple[str, str]:
    """返回（建议协议, 来源），不写 state。

    decision 用 use_model=False，避免在决策前多打一次路由模型；
    skill_route 保留 use_model=True 兼容旧测试/脚本。
    """
    if state.skill:
        rule_choice = route_rule(state.latest_user_message)
        if rule_choice != DEFAULT_NAME and rule_choice != state.skill:
            return rule_choice, "reroute"
        return state.skill, "sticky"
    if use_model:
        return route(state.latest_user_message), "router"
    rule_choice = route_rule(state.latest_user_message)
    return rule_choice, "rule"


def skill_route(state: ConsultationState) -> dict:
    requested, source = suggested_skill_name(state, use_model=True)
    skill = load_skill(requested)
    manifest = skill.manifest
    missing = compute_missing(state.collected_facts, manifest.required_fields)
    scope = current_trace()

    return {
        "skill": manifest.name,
        "protocol": manifest.name,
        "missing_fields": missing,
        "trace": [
            {
                "node": "skill_route",
                "skill": manifest.name,
                "protocol": manifest.name,
                "source": source,
                "missing_count": len(missing),
                "required_count": len(manifest.required_fields),
                "trace_id": scope.trace_id if scope else "",
            }
        ],
    }
