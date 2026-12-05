import { useState } from "react";

export const THINKING_NODE_META = {
  risk_check: {
    label: "急症与安全初筛",
    hint: "排查是否存在需立即急诊的高危症状信号",
  },
  intake: {
    label: "主诉与症状提取",
    hint: "结构化理解不适部位、持续时间与伴随表现",
  },
  decision: {
    label: "临床协议与路径规划",
    hint: "匹配对应专病临床协议并决定检索工具",
  },
  tool: {
    label: "权威医学指南检索",
    hint: "从本地专家共识与卫健委指南库召回依据",
  },
  followup: {
    label: "生成精准追问",
    hint: "补充关键鉴别信息以缩小就医方向",
  },
  answer: {
    label: "组织结构化健康建议",
    hint: "综合检索依据生成分点式科普与就医方案",
  },
  general_answer: {
    label: "组织健康科普回复",
    hint: "整理清晰易懂的通用健康答复",
  },
  output: {
    label: "安全边界与合规复核",
    hint: "校验无越界诊断或处方建议并补充风险提示",
  },
};

function formatDuration(ms) {
  if (!Number.isFinite(ms) || ms <= 0) return "";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

const ACTION_LABELS = {
  call_tool: "调用知识工具",
  answer: "直接组织答复",
  followup: "补充关键追问",
  general: "通用健康回复",
};

const TOOL_LABELS = {
  guideline_retrieve: "医学指南检索",
  department_route: "科室分诊匹配",
  red_flag_check: "红旗急症核查",
};

function formatSummary(summary, fallbackHint = "") {
  if (!summary) return fallbackHint;
  if (typeof summary === "string") return summary.trim() || fallbackHint;
  if (typeof summary !== "object") return String(summary);

  const parts = [];
  if (summary.risk_level) {
    parts.push(`初筛结果：${summary.risk_level === "safe" ? "未见急症红旗" : summary.risk_level}`);
  }
  if (summary.skill) {
    parts.push(`匹配协议：${summary.skill}`);
  }
  if (summary.final_action) {
    parts.push(`策略：${ACTION_LABELS[summary.final_action] || summary.final_action}`);
  }
  if (summary.called) {
    const toolName = Array.isArray(summary.called)
      ? summary.called.map((t) => TOOL_LABELS[t] || t).join("、")
      : TOOL_LABELS[summary.called] || String(summary.called);
    parts.push(`工具：${toolName}`);
  }
  if (summary.boundary_level) {
    parts.push(`安全核验：${summary.boundary_level === "safe" ? "通过" : summary.boundary_level}`);
  }
  if (summary.result_status && !summary.boundary_level) {
    parts.push(`状态：${summary.result_status}`);
  }
  return parts.length > 0 ? parts.join(" · ") : fallbackHint;
}

/**
 * Agent 思考过程时间线卡片：
 * - isLive=true 时默认展开，展示实时呼吸动效与当前步态；
 * - isLive=false 时默认折叠为极简质感胶囊，点击可展开回溯各阶段详情与耗时。
 */
export default function ThinkingTimeline({ steps, isLive = false, totalMs = 0 }) {
  const [expanded, setExpanded] = useState(isLive);

  if (!steps || steps.length === 0) return null;

  const runningStep = [...steps].reverse().find((s) => s.status === "running");
  const doneCount = steps.filter((s) => s.status === "done").length;
  const computedTotal =
    totalMs ||
    steps.reduce((acc, item) => acc + (Number(item.durationMs) || 0), 0);
  const durationLabel = formatDuration(computedTotal);

  const isOpen = isLive ? true : expanded;

  return (
    <div className={`thinking-panel ${isLive ? "is-live" : "is-settled"}`}>
      <button
        type="button"
        className="thinking-header"
        onClick={() => !isLive && setExpanded((prev) => !prev)}
        aria-expanded={isOpen}
      >
        <span className="thinking-title-wrap">
          <span className={`thinking-orb ${isLive ? "spinning" : "settled"}`}>
            {isLive ? "✳" : "✓"}
          </span>
          <span className="thinking-title">
            {isLive
              ? runningStep
                ? `正在${THINKING_NODE_META[runningStep.node]?.label || runningStep.label || "分析"}…`
                : "正在深度思考…"
              : "已完成深度思考"}
          </span>
          <span className="thinking-meta-pill">
            {isLive ? `${doneCount}/${steps.length} 步` : `${steps.length} 步`}
            {durationLabel ? ` · ${durationLabel}` : ""}
          </span>
        </span>
        {!isLive && (
          <span className={`thinking-chevron ${isOpen ? "open" : ""}`}>▾</span>
        )}
      </button>

      {isOpen && (
        <ol className="thinking-timeline">
          {steps.map((step, idx) => {
            const meta = THINKING_NODE_META[step.node] || {};
            const label = String(meta.label || step.label || step.node || "");
            const detail = formatSummary(step.summary, meta.hint || "");
            const stepDuration = formatDuration(step.durationMs);

            return (
              <li
                key={`${step.node}-${idx}`}
                className={`thinking-step status-${step.status || "done"}`}
              >
                <span className="thinking-dot" aria-hidden="true" />
                <div className="thinking-step-body">
                  <div className="thinking-step-row">
                    <span className="thinking-step-label">{label}</span>
                    {stepDuration && (
                      <span className="thinking-step-time">{stepDuration}</span>
                    )}
                  </div>
                  {detail && <div className="thinking-step-detail">{detail}</div>}
                </div>
              </li>
            );
          })}
        </ol>
      )}
    </div>
  );
}
