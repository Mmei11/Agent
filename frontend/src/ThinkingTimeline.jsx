import { useState } from "react";

export const THINKING_NODE_META = {
  entry_route: "识别问诊模式",
  deep_search: "多源医学文献与指南检索",
  report: "报告指标提取与参考范围核查",
  drug: "药盒识别与说明书安全核对",
  task_output: "整理结果",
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
  nmpa_drug_lookup: "国产药品说明书查询",
  clinical_lab_reference: "检验参考范围核查",
};

function AtomIcon({ spinning = false }) {
  return (
    <svg
      className={`af-svg-icon ${spinning ? "spinning" : ""}`}
      width="16"
      height="16"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <ellipse cx="12" cy="12" rx="10" ry="4.2" transform="rotate(30 12 12)" />
      <ellipse cx="12" cy="12" rx="10" ry="4.2" transform="rotate(-30 12 12)" />
      <circle cx="12" cy="12" r="1.6" fill="currentColor" />
    </svg>
  );
}

function SearchIcon() {
  return (
    <svg
      width="14"
      height="14"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <circle cx="11" cy="11" r="7.5" />
      <path d="m20 20-3.8-3.8" />
    </svg>
  );
}

function CapIcon() {
  return (
    <svg
      width="14"
      height="14"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.9"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="M22 10v6M2 10l10-5 10 5-10 5z" />
      <path d="M6 12v5c3 3 9 3 12 0v-5" />
    </svg>
  );
}

function LinkIcon() {
  return (
    <svg
      width="12"
      height="12"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71" />
      <path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71" />
    </svg>
  );
}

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
 * - `mode === "deep_search"`：1:1 复刻蚂蚁阿福深度搜索思维链：
 *   - 实时阶段先展开渲染：智能搜索关键词胶囊 -> 检索到 X 篇相关权威内容列表 -> 随后正文流式输出；
 *   - 完成后默认收起为 `已深度思考（用时 Xs）`，可点击随时展开查看。
 * - 其他模式（`health_qa` 等）：极简 Claude 风格 `Thinking...` / `Thought for Xs ›`。
 */
export default function ThinkingTimeline({
  steps,
  isLive = false,
  totalMs = 0,
  mode = "health_qa",
  searchStats = null,
  liveThinking = null,
}) {
  const [expanded, setExpanded] = useState(false);
  const [showAllDocs, setShowAllDocs] = useState(false);

  const computedTotal =
    totalMs ||
    (steps || []).reduce((acc, item) => acc + (Number(item.durationMs) || 0), 0);
  const durationLabel = formatDuration(computedTotal);

  if (mode === "deep_search") {
    const activeData = isLive ? liveThinking : searchStats;
    const queries = activeData?.queries || [];
    const retrievedItems = activeData?.retrieved_items || [];
    const retrievedCount = activeData?.retrieved_count ?? retrievedItems.length;
    const stage = activeData?.stage || (retrievedItems.length > 0 ? "retrieved" : "searching");
    const visibleDocs = showAllDocs ? retrievedItems : retrievedItems.slice(0, 4);
    const isOpen = isLive ? true : expanded;

    if (!isLive && !steps?.length && !retrievedItems.length && !queries.length) {
      return null;
    }

    return (
      <div className={`af-thinking ${isLive ? "is-live" : "is-settled"}`}>
        {isLive ? (
          <div className="af-thinking-head">
            <span className="af-thinking-head-left">
              <span className="af-atom-wrap">
                <AtomIcon spinning />
              </span>
              <span>
                {stage === "retrieved"
                  ? `深度思考中 · 已检索 ${retrievedCount} 篇权威资料…`
                  : "正在规划检索式并搜索权威文献…"}
              </span>
            </span>
          </div>
        ) : (
          <button
            type="button"
            className="af-thinking-head af-thinking-btn"
            onClick={() => setExpanded((prev) => !prev)}
            aria-expanded={isOpen}
          >
            <span className="af-thinking-head-left">
              <span className="af-atom-wrap">
                <AtomIcon />
              </span>
              <span>
                已深度思考{durationLabel ? `（用时 ${durationLabel}）` : ""}
              </span>
            </span>
            <span className={`af-chevron ${isOpen ? "open" : ""}`}>▾</span>
          </button>
        )}

        {isOpen && (queries.length > 0 || retrievedItems.length > 0) && (
          <div className="af-timeline">
            {queries.length > 0 && (
              <div className="af-tl-node">
                <span className="af-tl-icon af-icon-search">
                  <SearchIcon />
                </span>
                <div className="af-tl-content">
                  <div className="af-tl-title">
                    {stage === "searching" && isLive ? "智能搜索进行中…" : "智能搜索已完成"}
                  </div>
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
                <span className="af-tl-icon af-icon-cap">
                  <CapIcon />
                </span>
                <div className="af-tl-content">
                  <div className="af-tl-title">
                    检索到 {retrievedCount} 篇相关权威内容，{isLive ? "分析中…" : "已完成交叉提炼"}
                  </div>
                  <ul className="af-doc-list">
                    {visibleDocs.map((doc, dIdx) => (
                      <li key={dIdx} className="af-doc-item">
                        <span className="af-doc-link-icon">
                          <LinkIcon />
                        </span>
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
                        : `展开全部 ${retrievedItems.length} 篇文献 ▾`}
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

  // 其他模式（health_qa 等）：极简 Claude 风格 Thinking...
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
