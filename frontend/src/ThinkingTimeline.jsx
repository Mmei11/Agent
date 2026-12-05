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
 * 思考过程展示组件：
 * - `mode === "deep_search"`：1:1 对标蚂蚁阿福「已深度思考（用时Xs）」折叠时间线（含检索关键词胶囊 + 检索文献列表）；
 * - 其他模式（如 `health_qa`）：保持极简 Claude 风格 `Thinking...` / `Thought for Xs ›`。
 */
export default function ThinkingTimeline({
  steps,
  isLive = false,
  totalMs = 0,
  mode = "health_qa",
  searchStats = null,
}) {
  const [expanded, setExpanded] = useState(false);
  const [showAllDocs, setShowAllDocs] = useState(false);

  const computedTotal =
    totalMs ||
    (steps || []).reduce((acc, item) => acc + (Number(item.durationMs) || 0), 0);
  const durationLabel = formatDuration(computedTotal);

  // 1. 深度搜索模式：蚂蚁阿福风格高级思维链
  if (mode === "deep_search") {
    if (isLive) {
      const runningStep = [...(steps || [])].reverse().find((s) => s.status === "running");
      const liveText = runningStep
        ? THINKING_NODE_META[runningStep.node] || runningStep.label
        : "正在检索多源权威医学文献";
      return (
        <div className="af-thinking is-live">
          <div className="af-thinking-head">
            <span className="af-atom-icon spinning">⚛</span>
            <span>正在深度思考（{liveText}…）</span>
          </div>
        </div>
      );
    }

    const queries = searchStats?.queries || [];
    const retrievedItems = searchStats?.retrieved_items || [];
    const retrievedCount = searchStats?.retrieved_count ?? retrievedItems.length;
    const visibleDocs = showAllDocs ? retrievedItems : retrievedItems.slice(0, 4);

    if (!steps?.length && !retrievedItems.length) return null;

    return (
      <div className="af-thinking is-settled">
        <button
          type="button"
          className="af-thinking-head af-thinking-btn"
          onClick={() => setExpanded((prev) => !prev)}
          aria-expanded={expanded}
        >
          <span className="af-thinking-head-left">
            <span className="af-atom-icon">⚛</span>
            <span>
              已深度思考{durationLabel ? `（用时 ${durationLabel}）` : ""}
            </span>
          </span>
          <span className={`af-chevron ${expanded ? "open" : ""}`}>▾</span>
        </button>

        {expanded && (
          <div className="af-timeline">
            {queries.length > 0 && (
              <div className="af-tl-node">
                <span className="af-tl-icon">🔍</span>
                <div className="af-tl-content">
                  <div className="af-tl-title">智能搜索已完成</div>
                  <div className="af-query-pills">
                    {queries.map((q, qIdx) => (
                      <span key={qIdx} className="af-query-pill">
                        {q}
                      </span>
                    ))}
                  </div>
                </div>
              </div>
            )}

            {retrievedItems.length > 0 && (
              <div className="af-tl-node">
                <span className="af-tl-icon">🎓</span>
                <div className="af-tl-content">
                  <div className="af-tl-title">
                    检索到 {retrievedCount} 篇相关权威内容，已完成交叉提炼
                  </div>
                  <ul className="af-doc-list">
                    {visibleDocs.map((doc, dIdx) => (
                      <li key={dIdx} className="af-doc-item">
                        <span className="af-doc-link-icon">🔗</span>
                        <span className="af-doc-title">{doc.title}</span>
                        {doc.tag && <span className="af-doc-tag">{doc.tag}</span>}
                      </li>
                    ))}
                  </ul>
                  {retrievedItems.length > 4 && (
                    <button
                      type="button"
                      className="af-expand-docs"
                      onClick={() => setShowAllDocs((prev) => !prev)}
                    >
                      {showAllDocs
                        ? "收起文献列表 ▴"
                        : `展开全部 ${retrievedItems.length} 篇资料 ▾`}
                    </button>
                  )}
                </div>
              </div>
            )}
          </div>
        )}
      </div>
    );
  }

  // 2. 其他模式（health_qa 等）：极简 Claude 风格 Thinking...
  if (!steps || steps.length === 0) {
    return isLive ? (
      <div className="claude-thinking is-live">
        <span className="claude-thinking-shimmer">Thinking...</span>
      </div>
    ) : null;
  }

  const runningStep = [...steps].reverse().find((s) => s.status === "running");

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
