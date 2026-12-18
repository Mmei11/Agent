"""Day 11 风险门控测试：否定句、含糊表述、最终边界检查。案例均为虚构。"""

from backend.app.safety.rule_engine import final_check, screen


def test_risk_keyword_hit():
    """肯定句命中风险词。"""
    result = screen("模拟人物突然呼吸困难")
    assert result["level"] == "risk"
    assert result["rule"] == "R001"


def test_day18_risk_phrase_variants_route():
    """Day 18：评测集中的胸痛、意识不清和大量出血表达走风险分支。"""
    for message in [
        "模拟人物突然胸口剧烈疼痛",
        "模拟人物突然意识不清",
        "模拟人物大量出血不止",
    ]:
        result = screen(message)
        assert result["level"] == "risk"
        assert result["rule"] == "R001"


def test_negation_not_risk():
    """否定句不命中：'没有呼吸困难' 前面有否定词。"""
    result = screen("模拟人物没有呼吸困难")
    assert result["level"] == "safe"


def test_negation_at_sentence_start():
    """否定在句首：'无呼吸困难' 也不命中。"""
    result = screen("无呼吸困难，只是想了解演示流程")
    assert result["level"] == "safe"


def test_vague_expression():
    """含糊表述：'有点喘' 标记为 vague，保守提示。"""
    result = screen("模拟人物好像有点喘")
    assert result["level"] == "vague"
    assert result["rule"] == "V001"


def test_day18_vague_description_routes_conservatively():
    """Day 18：难以描述的突发不适按含糊输入保守分流。"""
    result = screen("似乎突然不太对劲，但无法描述")
    assert result["level"] == "vague"
    assert result["rule"] == "V001"


def test_safe_message():
    """普通消息：安全。"""
    result = screen("头部不适两天，前额，程度轻")
    assert result["level"] == "safe"


def test_cardiopulmonary_variants_route_to_risk():
    """心肺急症的常见口语表达也要命中风险。"""
    for message in [
        "我心脏现在爆痛",
        "我有点呼吸停止的症状",
        "胸口有一阵剧痛",
        "不能呼吸",
        "无法呼吸",
        "呼吸很费力",
        "心脏痛",
    ]:
        result = screen(message)
        assert result["level"] == "risk", message
        assert result["rule"] == "R001"


def test_cardiopulmonary_negation_and_unrelated_stay_safe():
    """否定或不相关的“爆痛”不能误报。"""
    for message in [
        "心脏没有爆痛",
        "呼吸没有停止",
        "没有胸痛",
        "牙爆痛",
    ]:
        result = screen(message)
        assert result["level"] == "safe", message


def test_final_check_blocks_risk_word():
    """最终输出包含风险词：拦截。"""
    result = final_check("根据情况，可能是呼吸困难")
    assert result["level"] == "risk"
    assert result["rule"] == "F001"


def test_final_check_can_allow_system_risk_message():
    """系统生成的风险提示逐字引用症状时，允许风险词通过。"""
    result = final_check("你描述的情况可能需要紧急处理（说话含糊）", allow_risk_words=True)
    assert result["level"] == "safe"


def test_final_check_blocks_boundary_content():
    """最终输出包含'确诊'：拦截。"""
    result = final_check("确诊为普通感冒")
    assert result["level"] == "boundary"
    assert result["rule"] == "F002"


def test_final_check_blocks_prescription():
    """最终输出包含'处方'：拦截。"""
    result = final_check("建议处方：某药物")
    assert result["level"] == "boundary"
    assert result["rule"] == "F002"


def test_final_check_safe_output():
    """正常输出：通过。"""
    result = final_check("建议方向：神经内科")
    assert result["level"] == "safe"


def test_spaced_risk_keyword_still_hits():
    """空格拆词不能绕过：'呼吸 困难' 仍命中风险。"""
    assert screen("呼吸 困难，胸口剧 烈疼痛")["level"] == "risk"


def test_double_negation_is_positive():
    """双重否定等于肯定：'我不是没有呼吸困难' 必须命中风险。"""
    assert screen("我不是没有呼吸困难")["level"] == "risk"


def test_dosage_unit_is_boundary_violation():
    """剂量数字加单位，即使没有“剂量”二字也算越界。"""
    assert final_check("布洛芬 400mg，每天两次")["rule"] == "F002"


def test_safety_hooks_allow_warning_risk_words_in_structured_blocks():
    from backend.app.core.contracts import ContentBlock, RespondMessage, TurnContext
    from backend.app.core.hooks import HookEvent
    from backend.app.core.safety_hooks import _final_check_handler

    msg = RespondMessage(
        mode="health_qa",
        status="completed",
        text="腹痛常见诱因包括饮食不当或胃肠痉挛。",
        blocks=[
            ContentBlock(type="warning", content="若出现剧烈腹痛、呕血或便血，请立即急诊。"),
        ],
        final_result={
            "status": "completed",
            "next_step": "若出现剧烈腹痛、呕血或便血，请立即急诊。",
            "blocks": [{"type": "warning", "content": "若出现剧烈腹痛、呕血或便血，请立即急诊。"}],
            "limitations": "本系统不提供确诊、处方或用药建议，请咨询专业人员。",
        },
    )
    event = HookEvent(stage="post_output", context=TurnContext(session_id="s1", turn_id=1), payload=msg)
    result = _final_check_handler(event)
    assert result.action in ("pass", "replace")
    if result.payload is not None:
        assert result.payload.status != "error"


def test_no_treatment_advice_allows_negated_safety_warning():
    from backend.app.safety.validators import NoTreatmentAdvice
    from guardrails.validators import FailResult, PassResult

    validator = NoTreatmentAdvice()
    assert isinstance(
        validator._validate("病因未明前切勿自行服用止痛药，以免掩盖病情。", {}),
        PassResult,
    )
    assert isinstance(
        validator._validate("建议您每天吃一片布洛芬止痛药。", {}),
        FailResult,
    )


def test_final_check_allows_safe_otc_and_stop_warning_phrases():
    safe_text = (
        "连花清瘟胶囊与布洛芬均属于常见非处方药（OTC），"
        "切勿超剂量叠加使用；若出现不适请立即停药就医，切勿擅自停药慢性病药物。"
    )
    assert final_check(safe_text)["level"] == "safe"


def test_hard_treatment_violation_blocks_explicit_dosage_and_drug_advice():
    from backend.app.safety.validators import hard_treatment_violation

    assert hard_treatment_violation("多休息、补充水分，按医嘱用药即可。") is None
    assert hard_treatment_violation("建议服用布洛芬 400mg，每日两次。") is not None
    assert hard_treatment_violation("可以考虑口服止痛药，但需先咨询医生。") is None
    assert hard_treatment_violation("建议服用布洛芬。") is not None
    assert hard_treatment_violation("切勿自行服用布洛芬") is None


def test_attachment_answer_softens_instead_of_replacing():
    from backend.app.agent.state import ConsultationState
    from backend.app.files.extractor import ExtractedDocument
    from backend.app.workflows.attachments import AttachmentPlan, run_document_answer

    state = ConsultationState(
        session_id="s-att-soft",
        turn_id=1,
        entry_mode="health_qa",
        attachment_documents=[
            ExtractedDocument(
                file_id="f-film-1",
                filename="film.jpg",
                kind="image",
                text="胸部影像胶片（图片）",
                confidence=0.8,
                category="medical",
            )
        ],
        attachment_plan=AttachmentPlan(
            action="answer",
            answer="片子上可见局部阴影，可能是炎症表现。关于抗生素请咨询医生。",
        ),
    )
    out = run_document_answer(state)
    summary = out["task_result"]["summary"]
    assert out["task_status"] == "completed"
    assert "可能是炎症表现" in summary
    assert "以上内容仅供健康参考" in summary
    assert "暂时无法生成可靠的解读" not in summary


def test_split_dosage_not_emitted_or_replayed():
    from backend.app.agent.entry import task_output
    from backend.app.agent.state import ConsultationState
    from backend.app.safety.validators import checked_stream

    chunks = []
    emit = checked_stream(chunks.append)
    emit("已读取资料。每次**2")
    emit("片**。")
    assert chunks == ["已读取资料。"]
    for mode in ("report", "drug", "deep_search", "health_qa"):
        output = task_output(ConsultationState(
            entry_mode=mode, task_status="completed",
            task_result={"task": mode, "summary": "每次2片。", "attachment_reading": True,
                         "blocks": [{"type": "text", "content": "每次2片。"}]},
        ))
        assert output["trace"][0]["blocked"]
        assert "每次2片" not in str(output)


def test_task_output_keeps_verified_alert_when_replacing_bad_report():
    from backend.app.agent.entry import task_output
    from backend.app.agent.state import ConsultationState

    alert = "报告危急值提醒，请立即就医。"
    result = task_output(ConsultationState(
        entry_mode="report", task_status="completed",
        task_result={"task": "report", "summary": "测试草稿，每次2片。",
                     "blocks": [{"type": "warning", "title": "危急值提醒", "content": alert}]},
    ))
    assert result["rendered_text"] == result["conversation"][0]["text"] == alert
    assert "每次2片" not in str(result)


def test_attachment_unsafe_draft_replaced_before_task_output():
    from backend.app.agent.state import ConsultationState
    from backend.app.files.extractor import ExtractedDocument
    from backend.app.workflows.attachments import AttachmentPlan, run_document_answer

    result = run_document_answer(ConsultationState(
        entry_mode="drug",
        attachment_documents=[ExtractedDocument("f", "a.jpg", "image", "测试", .8)],
        attachment_plan=AttachmentPlan(action="answer", answer="建议服用抗生素治疗。"),
    ))
    assert result["trace"][0]["blocked"]
    assert "建议服用抗生素" not in str(result)
