import React from "react";

function renderInlineWithCitations(text, onCiteClick) {
  // 按 [1] 或 **bold** 拆分为行内节点
  const parts = String(text || "").split(/(\[\d+\]|\*\*[^*]+\*\*)/g);
  return parts.map((part, idx) => {
    const citeMatch = /^\[(\d+)\]$/.exec(part);
    if (citeMatch) {
      const num = Number(citeMatch[1]);
      return (
        <button
          key={idx}
          type="button"
          className="ds-cite-badge"
          onClick={() => onCiteClick?.(num)}
          title={`查看第 ${num} 篇引用资料`}
        >
          [{num}]
        </button>
      );
    }
    const boldMatch = /^\*\*([^*]+)\*\*$/.exec(part);
    if (boldMatch) {
      return <strong key={idx}>{boldMatch[1]}</strong>;
    }
    return <React.Fragment key={idx}>{part}</React.Fragment>;
  });
}

/**
 * 深度搜索专用正文渲染器：
 * - 渲染 Markdown 标题 / 中文一级标题（一、二、...）/ 分点列表；
 * - 将行内 [1][2] 渲染为可点击角标，联动右侧引用资料抽屉。
 */
export default function DeepSearchBody({ text, onCiteClick }) {
  const lines = String(text || "").split("\n");

  return (
    <div className="ds-body">
      {lines.map((rawLine, idx) => {
        const line = rawLine.trim();
        if (!line) {
          return <div key={idx} className="ds-spacer" />;
        }

        // ### / ## 标题 或 中文一级标题（如 "一、诊断与评估要点"）
        const mdHeading = /^#{1,4}\s+(.+)$/.exec(line);
        if (mdHeading) {
          return (
            <h3 key={idx} className="ds-h1">
              {renderInlineWithCitations(mdHeading[1], onCiteClick)}
            </h3>
          );
        }
        if (/^[一二三四五六七八九十]+、\s*.+/.test(line)) {
          return (
            <h3 key={idx} className="ds-h1">
              {renderInlineWithCitations(line, onCiteClick)}
            </h3>
          );
        }

        // 二级小标题或列表项
        if (/^[-*]\s+/.test(line)) {
          return (
            <div key={idx} className="ds-bullet">
              <span className="ds-bullet-dot">•</span>
              <span>{renderInlineWithCitations(line.replace(/^[-*]\s+/, ""), onCiteClick)}</span>
            </div>
          );
        }
        if (/^\d+\.\s+/.test(line) && line.length < 48) {
          return (
            <h4 key={idx} className="ds-h2">
              {renderInlineWithCitations(line, onCiteClick)}
            </h4>
          );
        }

        return (
          <p key={idx} className="ds-p">
            {renderInlineWithCitations(line, onCiteClick)}
          </p>
        );
      })}
    </div>
  );
}
