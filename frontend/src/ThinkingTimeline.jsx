import { useState } from "react";

export const THINKING_NODE_META = {
  entry_route: "识别问诊模式",
  deep_search: "多源医学文献与指南检索",
  task_output: "整理研究简报",
  risk_check: "安全边界初筛",
  intake: "理解主诉与症状",
  decision: "匹配临床协议",
  tool: "检索权威医学指南",
  followup: "生成精准追问",
  answer: "整理健康科普建议",
  general_answer: "整理通用健康回复",
  output: "安全合规复核",
};

const ACTION_LABELS = {
  call_tool: "调用知识工具",
  answer: "组织答复",
  followup: "补充追问",
  general: "通用回复",
};

const TOOL_LABELS = {
  guideline_retrieve: "医学指南检索",
  department_route: "科室分诊匹配",
  red_flag_check: "红旗急症核查",
};

function formatDuration(ms) {
  if (!Number.isFinite(ms) || ms <= 0) return "";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

function formatSummary(summary) {
  if (!summary) return "";
  if (typeof summary === "string") return summary.trim();
  if (typeof summary !== "object") return String(summary);

  const parts = [];
  if (summary.skill) parts.push(`协议 ${summary.skill}`);
  if (summary.final_action) {
    parts.push(ACTION_LABELS[summary.final_action] || summary.final_action);
  }
  if (summary.called) {
    const toolName = Array.isArray(summary.called)
      ? summary.called.map((t) => TOOL_LABELS[t] || t).join("、")
      : TOOL_LABELS[summary.called] || String(summary.called);
    parts.push(toolName);
  }
  if (summary.risk_level) {
    parts.push(summary.risk_level === "safe" ? "初筛安全" : `风险 ${summary.risk_level}`);
  }
  if (summary.boundary_level) {
    parts.push(summary.boundary_level === "safe" ? "合规通过" : summary.boundary_level);
  }
  return parts.join(" · ");
}

/**
 * 极简 Claude 风格 Thinking... 组件：
 * - 进行中：只展示一行柔和脉冲的 `Thinking...`；
 * - 完成后：默认收起为一行浅灰 `Thought for Xs ›`，点击可展开查看简洁文本列表。
 */
export default function ThinkingTimeline({ steps, isLive = false, totalMs = 0 }) {
  const [expanded, setExpanded] = useState(false);

  if (!steps || steps.length === 0) {
    return isLive ? (
      <div className="claude-thinking is-live">
        <span className="claude-thinking-shimmer">Thinking...</span>
      </div>
    ) : null;
  }

  const runningStep = [...steps].reverse().find((s) => s.status === "running");
  const computedTotal =
    totalMs ||
    steps.reduce((acc, item) => acc + (Number(item.durationMs) || 0), 0);
  const durationLabel = formatDuration(computedTotal);

  if (isLive) {
    const liveLabel = runningStep
      ? THINKING_NODE_META[runningStep.node] || runningStep.label
      : "";
    return (
      <div className="claude-thinking is-live">
        <span className="claude-thinking-shimmer">
          {liveLabel ? `Thinking · ${liveLabel}...` : "Thinking..."}
        </span>
      </div>
    );
  }

  return (
    <div className="claude-thinking is-settled">
      <button
        type="button"
        className="claude-thinking-toggle"
        onClick={() => setExpanded((prev) => !prev)}
        aria-expanded={expanded}
      >
        <span>{durationLabel ? `Thought for ${durationLabel}` : "Thought"}</span>
        <span className={`claude-thinking-caret ${expanded ? "open" : ""}`}>›</span>
      </button>

      {expanded && (
        <div className="claude-thinking-body">
          {steps.map((step, idx) => {
            const label = String(
              THINKING_NODE_META[step.node] || step.label || step.node || ""
            );
            const detail = formatSummary(step.summary);
            const stepDur = formatDuration(step.durationMs);
            return (
              <div key={`${step.node}-${idx}`} className="claude-thinking-line">
                <span>
                  {label}
                  {detail ? `（${detail}）` : ""}
                </span>
                {stepDur && <span className="claude-thinking-dur">{stepDur}</span>}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
