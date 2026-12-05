import React from "react";

function cleanResidualMarkup(text) {
  return String(text || "")
    .replace(/<[^>]+>/g, "")
    .replace(/\s*\[[^\]]*[\u4e00-\u9fff]+[^\]]*\]/g, "")
    .replace(/\[\s*\]/g, "")
    .replace(/[,，]\s*(?=[。：:;；])/g, "");
}

function renderInlineWithCitations(text, onCiteClick) {
  const cleaned = cleanResidualMarkup(text);
  // 按 [1] 或 **bold** 或 `code` 拆分为行内节点
  const parts = cleaned.split(/(\[\d+\]|\*\*[^*]+\*\*|`[^`]+`)/g);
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
    const codeMatch = /^`([^`]+)`$/.exec(part);
    if (codeMatch) {
      return (
        <code key={idx} className="ds-inline-code">
          {codeMatch[1]}
        </code>
      );
    }
    return <React.Fragment key={idx}>{part}</React.Fragment>;
  });
}

/**
 * 深度搜索专用正文渲染器：
 * - 完整支持 Markdown 标题（#/##/###）、中文一级标题（一、...）、无序/有序列表、加粗与行内代码；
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

        // ### / ## / # 标题
        const mdHeading = /^#{1,4}\s*(.+)$/.exec(line);
        if (mdHeading) {
          return (
            <h3 key={idx} className="ds-h1">
              {renderInlineWithCitations(mdHeading[1], onCiteClick)}
            </h3>
          );
        }

        // 中文一级标题（如 "一、诊断与评估要点"）
        if (/^[一二三四五六七八九十]+、\s*.+/.test(line)) {
          return (
            <h3 key={idx} className="ds-h1">
              {renderInlineWithCitations(line, onCiteClick)}
            </h3>
          );
        }

        // 无序列表项（- / *）
        if (/^[-*•]\s+/.test(line)) {
          return (
            <div key={idx} className="ds-bullet">
              <span className="ds-bullet-dot">•</span>
              <span className="ds-bullet-text">
                {renderInlineWithCitations(line.replace(/^[-*•]\s+/, ""), onCiteClick)}
              </span>
            </div>
          );
        }

        // 有序列表项（1. / 2. ...）
        const orderedMatch = /^(\d+)\.\s+(.+)$/.exec(line);
        if (orderedMatch) {
          return (
            <div key={idx} className="ds-bullet">
              <span className="ds-ordered-num">{orderedMatch[1]}.</span>
              <span className="ds-bullet-text">
                {renderInlineWithCitations(orderedMatch[2], onCiteClick)}
              </span>
            </div>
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
