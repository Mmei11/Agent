import { useEffect, useState } from "react";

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

const DEEP_SEARCH_STEPS = [
  { step: 0, title: "问题分析" },
  { step: 1, title: "文库搜索" },
  { step: 2, title: "思路规划" },
  { step: 3, title: "开始思考" },
];

function AtomIcon({ spinning = false }) {
  return (
    <svg
      className={`af-atom-svg ${spinning ? "is-spinning" : ""}`}
      width="18"
      height="18"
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

function SearchSparkIcon({ live = false }) {
  return (
    <svg
      className={`af-search-spark-icon ${live ? "is-live" : ""}`}
      width="22"
      height="22"
      viewBox="0 0 24 24"
      fill="none"
      aria-hidden="true"
    >
      <circle
        cx="10.2"
        cy="12"
        r="6.2"
        stroke="currentColor"
        strokeWidth="2.1"
      />
      <path
        d="m14.8 16.7 5 5"
        stroke="currentColor"
        strokeWidth="2.1"
        strokeLinecap="round"
      />
      <path
        className="af-search-spark"
        d="M18.6 2.3c.45 2.3 1.3 3.15 3.6 3.6-2.3.45-3.15 1.3-3.6 3.6-.45-2.3-1.3-3.15-3.6-3.6 2.3-.45 3.15-1.3 3.6-3.6Z"
      />
    </svg>
  );
}

function ChevronRightIcon() {
  return (
    <svg
      className="af-chevron-right-svg"
      width="12"
      height="12"
      viewBox="0 0 12 12"
      fill="none"
      aria-hidden="true"
    >
      <path
        d="M3.4 1.8 8 6l-4.6 4.2"
        stroke="currentColor"
        strokeWidth="2.2"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

function ChevronDownIcon({ className = "" }) {
  return (
    <svg
      className={className}
      width="10"
      height="10"
      viewBox="0 0 10 10"
      fill="none"
      aria-hidden="true"
    >
      <path
        d="M1.5 3.3 5 6.8l3.5-3.5"
        stroke="currentColor"
        strokeWidth="1.8"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

function CheckCircleIcon() {
  return (
    <svg
      width="16"
      height="16"
      viewBox="0 0 16 16"
      fill="none"
      aria-hidden="true"
    >
      <circle className="af-check-circle" cx="8" cy="8" r="8" />
      <path
        d="m4.5 8.1 2.2 2.2 4.8-4.9"
        stroke="#fff"
        strokeWidth="1.8"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

function SearchLineIcon({ loading = false }) {
  if (loading) {
    return <span className="af-spinner af-spinner-muted" aria-hidden="true" />;
  }
  return (
    <svg
      width="16"
      height="16"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <circle cx="11" cy="11" r="7.3" />
      <path d="m20 20-3.8-3.8" />
    </svg>
  );
}

function ReadLineIcon() {
  return (
    <svg
      width="16"
      height="16"
      viewBox="0 0 24 24"
      fill="none"
      aria-hidden="true"
    >
      <circle className="af-read-circle" cx="12" cy="12" r="12" />
      <path
        d="M12 6.4 4.8 9.7 12 13l7.2-3.3L12 6.4Z"
        fill="#fff"
      />
      <path
        d="M7.4 11.8v3.1c1.2 1.2 2.8 1.8 4.6 1.8s3.4-.6 4.6-1.8v-3.1"
        stroke="#fff"
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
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
      strokeWidth="2.2"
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
    parts.push(
      summary.risk_level === "safe" ? "初筛安全" : `风险 ${summary.risk_level}`,
    );
  }
  if (summary.boundary_level) {
    parts.push(summary.boundary_level === "safe" ? "合规通过" : summary.boundary_level);
  }
  return parts.join(" · ");
}

function shortDocSource(doc) {
  const source = String(doc?.source || "").trim();
  const tag = String(doc?.tag || "").trim();
  if (source && source.length <= 14) return source;
  return tag || source;
}

/**
 * 思考过程展示组件：
 * - `mode === "deep_search"`：复刻蚂蚁阿福深度搜索思维链：
 *   - 顶部白色总检索卡片：文献检索中… / 总计检索 N 篇专业文献，引用 M 篇，实时显示四步进度；
 *   - 下方思考折叠条：思考中... / 已深度思考（用时 X 秒），展开显示检索关键词、文献阅读过程与参考列表；
 *   - 完成后默认收起，点击总检索卡片打开引用资料抽屉。
 * - 其他模式：Claude Code 风格思考链，完成后可以展开查看步骤和耗时。
 */
export default function ThinkingTimeline({
  steps,
  isLive = false,
  totalMs = 0,
  mode = "health_qa",
  searchStats = null,
  liveThinking = null,
  citedCount = null,
  onOpenCitations = null,
}) {
  const [expanded, setExpanded] = useState(false);
  const [showAllDocs, setShowAllDocs] = useState(false);
  const [showAllQueries, setShowAllQueries] = useState(false);
  const [stepIndex, setStepIndex] = useState(0);
  const [liveElapsedMs, setLiveElapsedMs] = useState(0);
  const liveStage = liveThinking?.stage || "";

  useEffect(() => {
    if (!isLive || mode !== "deep_search") {
      setStepIndex(0);
      return undefined;
    }
    if (liveStage === "retrieved" || (liveThinking?.retrieved_items || []).length > 0) {
      setStepIndex(3);
      return undefined;
    }
    setStepIndex(0);
    const timer = window.setInterval(() => {
      setStepIndex((prev) => (prev < DEEP_SEARCH_STEPS.length - 1 ? prev + 1 : prev));
    }, 750);
    return () => window.clearInterval(timer);
  }, [isLive, mode, liveStage, liveThinking?.retrieved_items]);

  useEffect(() => {
    if (!isLive || mode === "deep_search") return undefined;
    const startedAt = Date.now();
    setLiveElapsedMs(0);
    const timer = window.setInterval(() => {
      setLiveElapsedMs(Date.now() - startedAt);
    }, 100);
    return () => window.clearInterval(timer);
  }, [isLive, mode]);

  const computedTotal =
    totalMs ||
    (steps || []).reduce((acc, item) => acc + (Number(item.durationMs) || 0), 0);
  const durationLabel = formatDuration(computedTotal);

  if (mode === "deep_search") {
    const activeData = isLive ? liveThinking : searchStats;
    const queries = activeData?.queries || [];
    const retrievedItems = activeData?.retrieved_items || [];
    const retrievedCount = activeData?.retrieved_count ?? retrievedItems.length;
    const stage =
      activeData?.stage || (retrievedItems.length > 0 ? "retrieved" : "searching");
    const cited =
      !isLive && searchStats?.cited_count != null
        ? searchStats.cited_count
        : !isLive && citedCount != null
          ? citedCount
          : 0;
    const shownRetrieved = retrievedCount || cited;
    const visibleDocs = showAllDocs ? retrievedItems : retrievedItems.slice(0, 4);
    const visibleQueries = showAllQueries ? queries : queries.slice(0, 4);
    const moreQueryCount = Math.max(0, queries.length - 4);
    const isOpen = isLive ? true : expanded;

    const hasData =
      isLive ||
      queries.length > 0 ||
      retrievedItems.length > 0 ||
      shownRetrieved > 0 ||
      cited > 0 ||
      (steps || []).length > 0;
    if (!hasData) return null;

    const planning = isLive && !liveThinking;
    const searchDone = !isLive || stage === "retrieved" || retrievedItems.length > 0;
    const searchLoading = isLive && !searchDone;

    let headerText;
    if (isLive) {
      if (planning) headerText = "正在生成研究计划…";
      else if (stage === "retrieved" && shownRetrieved > 0) {
        headerText = `总计检索 ${shownRetrieved} 篇专业文献`;
      } else headerText = "文献检索中…";
    } else if (shownRetrieved > 0 || cited > 0) {
      headerText = `总计检索 ${shownRetrieved} 篇专业文献，引用 ${cited} 篇`;
    } else {
      headerText = "暂无文献";
    }

    const showHeaderArrow = shownRetrieved > 0 && isLive && stage === "retrieved";
    const settledSeconds = Math.round(computedTotal / 1000) || 0;
    const settleLabel = `已深度思考（用时${settledSeconds}秒）`;

    const firstTitle = String(retrievedItems[0]?.title || "").trim();
    const rawPurpose = String(queries[0] || "").trim();
    const purpose =
      rawPurpose.length > 28 ? `${rawPurpose.slice(0, 28)}…` : rawPurpose;
    const readingDoneText = firstTitle
      ? `从"${firstTitle}"等${retrievedItems.length}篇文献中 获取关于"${purpose || "当前问题"}"的专业信息`
      : retrievedItems.length > 0
        ? `已从 ${retrievedItems.length} 篇专业文献中提取相关信息`
        : "";

    const searchLineText = planning
      ? "正在理解问题并规划检索方向…"
      : searchDone
        ? "已完成关键词分析与专业文献检索"
        : "正在检索关键词与专业文献…";

    const headerMain = (
      <>
        <SearchSparkIcon live={isLive} />
        <span className="af-ds-header-text">{headerText}</span>
        {(showHeaderArrow || (!isLive && shownRetrieved > 0)) && (
          <span className="af-ds-header-arrow">
            <ChevronRightIcon />
          </span>
        )}
      </>
    );

    return (
      <div className={`af-ds ${isLive ? "is-live" : "is-settled"}`}>
        <div className="af-ds-header">
          {onOpenCitations ? (
            <button
              type="button"
              className="af-ds-header-main is-clickable"
              onClick={onOpenCitations}
              title="查看引用资料"
            >
              {headerMain}
            </button>
          ) : (
            <div className="af-ds-header-main">{headerMain}</div>
          )}
          <div className="af-ds-sub">
            深度搜索
            <span>: 基于权威文献与指南的综合分析</span>
          </div>

          {isLive && (
            <div className="af-steps">
              {DEEP_SEARCH_STEPS.map((item, idx) => {
                const state =
                  idx < stepIndex
                    ? "completed"
                    : idx === stepIndex
                      ? "active"
                      : "pending";
                return (
                  <div
                    key={item.step}
                    className={`af-step is-${state} ${
                      idx === DEEP_SEARCH_STEPS.length - 1 ? "is-last" : ""
                    }`}
                  >
                    <div className="af-step-circle-wrap">
                      <span className="af-step-circle">
                        {state === "completed" ? (
                          <CheckCircleIcon />
                        ) : (
                          <span className={`af-step-ring is-${state}`} />
                        )}
                      </span>
                      <span className="af-step-title">{item.title}</span>
                    </div>
                    {idx < DEEP_SEARCH_STEPS.length - 1 && (
                      <span className="af-step-connector" />
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>

        <div
          className={`af-think ${isLive ? "is-live" : "is-settled"} ${
            isOpen ? "is-open" : ""
          }`}
        >
          <button
            type="button"
            className="af-think-toggle"
            onClick={() => setExpanded((prev) => !prev)}
            aria-expanded={isOpen}
          >
            <span className="af-think-icon">
              <AtomIcon spinning={isLive} />
            </span>
            <span className="af-think-label">
              {isLive ? "思考中..." : settleLabel}
            </span>
            <span className={`af-think-chevron ${isOpen ? "is-open" : ""}`}>
              <ChevronDownIcon />
            </span>
          </button>

          {isOpen && (
            <div className="af-think-detail">
              {(queries.length > 0 || isLive) && (
                <>
                  <div className="af-process-line">
                    <span
                      className={`af-process-icon ${
                        searchLoading ? "is-loading" : ""
                      }`}
                    >
                      <SearchLineIcon loading={searchLoading} />
                    </span>
                    <span className="af-process-text">{searchLineText}</span>
                  </div>

                  {queries.length > 0 && (
                    <div className="af-keyword-row">
                      {searchDone && <span className="af-keyword-line" />}
                      {visibleQueries.map((q, qIdx) => (
                        <span key={qIdx} className="af-keyword-tag">
                          {q}
                        </span>
                      ))}
                      {!showAllQueries && moreQueryCount > 0 && (
                        <button
                          type="button"
                          className="af-keyword-tag af-keyword-more"
                          onClick={() => setShowAllQueries(true)}
                        >
                          +{moreQueryCount}
                        </button>
                      )}
                    </div>
                  )}
                </>
              )}

              {retrievedItems.length > 0 && readingDoneText && (
                <div className="af-process-line af-reading-line">
                  <span className="af-process-icon">
                    <ReadLineIcon />
                  </span>
                  <p className="af-process-text af-reading-text">
                    {readingDoneText}
                  </p>
                </div>
              )}

              {retrievedItems.length > 0 && (
                <>
                  <ul className="af-ref-list">
                    {visibleDocs.map((doc, dIdx) => {
                      const site = shortDocSource(doc);
                      return (
                        <li key={dIdx} className="af-ref-item">
                          <span className="af-ref-icon">
                            <LinkIcon />
                          </span>
                          <span className="af-ref-title">
                            {doc.title || "未命名文献"}
                          </span>
                          {site && <span className="af-ref-sitename">{site}</span>}
                        </li>
                      );
                    })}
                  </ul>
                  {retrievedItems.length > 4 && (
                    <button
                      type="button"
                      className="af-ref-more"
                      onClick={() => setShowAllDocs((prev) => !prev)}
                    >
                      <span>
                        {showAllDocs
                          ? "收起"
                          : `展开全部${retrievedItems.length}篇文献`}
                      </span>
                      <ChevronDownIcon
                        className={`af-ref-more-arrow ${
                          showAllDocs ? "is-open" : ""
                        }`}
                      />
                    </button>
                  )}
                </>
              )}
            </div>
          )}
        </div>
      </div>
    );
  }

  // 其余入口（健康问答 / 报告解读 / 药盒识别）：Claude Code 风格思考链。
  // 收起时只保留一行「✻ 已思考 Xs ›」，展开后显示灰色等宽步骤日志。
  if (!steps || steps.length === 0) {
    if (!isLive) return null;
  }

  const liveDuration = formatDuration(liveElapsedMs);
  const settledLabel = durationLabel ? `已思考 ${durationLabel}` : "已思考";
  const visibleSteps = steps || [];

  return (
    <div
      className={
        "cc-thought " +
        (isLive ? "is-live " : "is-settled ") +
        (expanded ? "is-open" : "")
      }
    >
      <button
        type="button"
        className="cc-thought-toggle"
        onClick={() => setExpanded((prev) => !prev)}
        aria-expanded={expanded}
        title={expanded ? "收起思考过程" : "展开思考过程"}
      >
        <span className="cc-thought-star" aria-hidden="true">
          ✻
        </span>
        <span className={"cc-thought-label" + (isLive ? " is-live" : "")}>
          {isLive ? "Thinking" : settledLabel}
        </span>
        {isLive && liveDuration && (
          <span className="cc-thought-live-time">{liveDuration}</span>
        )}
        <span className="cc-thought-chevron" aria-hidden="true">
          <svg
            width="12"
            height="12"
            viewBox="0 0 16 16"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.5"
            strokeLinecap="round"
            strokeLinejoin="round"
          >
            <path d="M6 3.5 10.5 8 6 12.5" />
          </svg>
        </span>
      </button>

      <div className="cc-thought-drawer" aria-hidden={!expanded}>
        <div className="cc-thought-drawer-inner">
          <div className="cc-thought-body">
            {visibleSteps.map((step, idx) => {
              const label = String(
                THINKING_NODE_META[step.node] ||
                  step.label ||
                  step.node ||
                  "",
              );
              const detail = formatSummary(step.summary);
              const stepDur = formatDuration(step.durationMs);
              return (
                <div
                  key={`${step.node}-${idx}`}
                  className="cc-thought-line"
                  data-status={step.status || "done"}
                >
                  <span className="cc-thought-mark" aria-hidden="true">
                    ›
                  </span>
                  <span className="cc-thought-step">
                    {label}
                    {detail && (
                      <span className="cc-thought-detail"> · {detail}</span>
                    )}
                  </span>
                  {stepDur && (
                    <span className="cc-thought-dur">{stepDur}</span>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      </div>
    </div>
  );
}
