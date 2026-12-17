import React from "react";

function cleanResidualMarkup(text) {
  return String(text || "")
    .replace(/<[^>]+>/g, "")
    .replace(/\s*\[[^\]]*[\u4e00-\u9fff]+[^\]]*\]/g, "")
    .replace(/\[\s*\]/g, "")
    .replace(/[,，]\s*(?=[。：:;；])/g, "");
}

// 模型偶尔只输出收尾的 **，如“花粉刺激**：”，补回开头的 ** 再交给行内渲染。
function repairMalformedBold(text) {
  return text.replace(
    /\*\*[^*\n]+\*\*|`[^`\n]+`|(^|[\s\-•])([^*\s\-•][^*\n]{0,40})\*\*(?=[：:]|$)/g,
    (match, prefix, label) => (label === undefined ? match : `${prefix}**${label}**`),
  );
}

function renderInlineWithCitations(text, onCiteClick, stripResiduals = true) {
  const withLineBreaks = String(text || "").split(/<br\s*\/?>/gi);
  if (withLineBreaks.length > 1) {
    return withLineBreaks.map((segment, segIdx) => (
      <React.Fragment key={segIdx}>
        {segIdx > 0 && <br />}
        {renderInlineWithCitations(segment, onCiteClick, stripResiduals)}
      </React.Fragment>
    ));
  }

  const cleaned = repairMalformedBold(
    stripResiduals ? cleanResidualMarkup(text) : String(text || ""),
  );
  // 按 [1]、**bold**、*italic* 或 `code` 拆分为行内节点
  const parts = cleaned.split(/(\[\d+\]|\*\*[^*]+\*\*|\*[^*\n]+\*|`[^`]+`)/g);
  return parts.map((part, idx) => {
    const citeMatch = /^\[(\d+)\]$/.exec(part);
    if (citeMatch && onCiteClick) {
      const num = Number(citeMatch[1]);
      return (
        <button
          key={idx}
          type="button"
          className="ds-cite-badge"
          onClick={() => onCiteClick(num)}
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
    const italicMatch = /^\*([^*\n]+)\*$/.exec(part);
    if (italicMatch) {
      return <em key={idx}>{italicMatch[1]}</em>;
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

export function ReplyInline({ text }) {
  return renderInlineWithCitations(text, undefined, false);
}

function splitTableCells(line) {
  const trimmed = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  return trimmed.split("|").map((cell) => cell.trim());
}

function isTableSeparator(line) {
  const cells = splitTableCells(line);
  return cells.length > 0 && cells.every((cell) => /^:?-{2,}:?$/.test(cell));
}

function renderBlocks(lines, onCiteClick, keyPrefix = "b") {
  const nodes = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i].trim();
    const key = `${keyPrefix}-${i}`;

    if (!line) {
      nodes.push(<div key={key} className="ds-spacer" />);
      i += 1;
      continue;
    }

    // 分割线 --- / ***
    if (/^(-{3,}|\*{3,})$/.test(line)) {
      nodes.push(<hr key={key} className="ds-hr" />);
      i += 1;
      continue;
    }

    // Markdown 表格（| 表头 | ... |\n| :--- | :--- |）
    if (
      line.startsWith("|") &&
      line.includes("|", 1) &&
      i + 1 < lines.length &&
      isTableSeparator(lines[i + 1].trim())
    ) {
      const headers = splitTableCells(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim().startsWith("|")) {
        rows.push(splitTableCells(lines[i].trim()));
        i += 1;
      }
      nodes.push(
        <div key={key} className="ds-table-wrap">
          <table className="ds-table">
            <thead>
              <tr>
                {headers.map((h, hIdx) => (
                  <th key={hIdx}>{renderInlineWithCitations(h, onCiteClick)}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((row, rIdx) => (
                <tr key={rIdx}>
                  {headers.map((_, cIdx) => (
                    <td key={cIdx}>
                      {renderInlineWithCitations(row[cIdx] ?? "", onCiteClick)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>,
      );
      continue;
    }

    // 引用块（> ...，支持内部嵌套列表/段落；跳过与底部重复的纯免责声明块）
    if (line.startsWith(">")) {
      const quoteLines = [];
      while (i < lines.length && lines[i].trim().startsWith(">")) {
        quoteLines.push(lines[i].trim().replace(/^>\s?/, ""));
        i += 1;
      }
      const joined = quoteLines.join(" ").trim();
      if (/^\*{0,2}免责声明[:：]?\*{0,2}/.test(joined) && joined.includes("仅供参考")) {
        continue;
      }
      nodes.push(
        <blockquote key={key} className="ds-blockquote">
          {renderBlocks(quoteLines, onCiteClick, `${key}-q`)}
        </blockquote>,
      );
      continue;
    }

    // ### / ## / # 标题
    const mdHeading = /^#{1,4}\s*(.+)$/.exec(line);
    if (mdHeading) {
      nodes.push(
        <h3 key={key} className="ds-h1">
          {renderInlineWithCitations(mdHeading[1], onCiteClick)}
        </h3>,
      );
      i += 1;
      continue;
    }

    // 中文一级标题（如 "一、诊断与评估要点"）
    if (/^[一二三四五六七八九十]+、\s*.+/.test(line)) {
      nodes.push(
        <h3 key={key} className="ds-h1">
          {renderInlineWithCitations(line, onCiteClick)}
        </h3>,
      );
      i += 1;
      continue;
    }

    // 无序列表项（- / *）
    if (/^[-*•]\s+/.test(line)) {
      nodes.push(
        <div key={key} className="ds-bullet">
          <span className="ds-bullet-dot">•</span>
          <span className="ds-bullet-text">
            {renderInlineWithCitations(line.replace(/^[-*•]\s+/, ""), onCiteClick)}
          </span>
        </div>,
      );
      i += 1;
      continue;
    }

    // 有序列表项（1. / 2. ...）
    const orderedMatch = /^(\d+)\.\s+(.+)$/.exec(line);
    if (orderedMatch) {
      nodes.push(
        <div key={key} className="ds-bullet">
          <span className="ds-ordered-num">{orderedMatch[1]}.</span>
          <span className="ds-bullet-text">
            {renderInlineWithCitations(orderedMatch[2], onCiteClick)}
          </span>
        </div>,
      );
      i += 1;
      continue;
    }

    nodes.push(
      <p key={key} className="ds-p">
        {renderInlineWithCitations(line, onCiteClick)}
      </p>,
    );
    i += 1;
  }

  return nodes;
}

/**
 * 统一 Markdown 正文渲染器：
 * - 完整支持标题（#/##/###、中文一级标题）、表格、引用块、分割线、无序/有序列表、加粗与行内代码；
 * - 将行内 [1][2] 渲染为可点击角标，联动右侧引用资料抽屉。
 */
export default function DeepSearchBody({ text, onCiteClick }) {
  const lines = String(text || "").split("\n");
  return <div className="ds-body">{renderBlocks(lines, onCiteClick)}</div>;
}

const StreamingLine = React.memo(function StreamingLine({ line }) {
  const trimmed = line.trim();
  if (!trimmed) return <div className="ds-spacer" />;
  if (/^(-{3,}|\*{3,})$/.test(trimmed)) return <hr className="ds-hr" />;
  const mdHeading = /^#{1,4}\s*(.+)$/.exec(trimmed);
  if (mdHeading) {
    return (
      <h3 className="ds-h1">{renderInlineWithCitations(mdHeading[1], undefined)}</h3>
    );
  }
  if (/^[一二三四五六七八九十]+、\s*.+/.test(trimmed)) {
    return <h3 className="ds-h1">{renderInlineWithCitations(trimmed, undefined)}</h3>;
  }
  if (/^[-*•]\s+/.test(trimmed)) {
    return (
      <div className="ds-bullet">
        <span className="ds-bullet-dot">•</span>
        <span className="ds-bullet-text">
          {renderInlineWithCitations(trimmed.replace(/^[-*•]\s+/, ""), undefined)}
        </span>
      </div>
    );
  }
  const orderedMatch = /^(\d+)\.\s+(.+)$/.exec(trimmed);
  if (orderedMatch) {
    return (
      <div className="ds-bullet">
        <span className="ds-ordered-num">{orderedMatch[1]}.</span>
        <span className="ds-bullet-text">
          {renderInlineWithCitations(orderedMatch[2], undefined)}
        </span>
      </div>
    );
  }
  if (trimmed.startsWith(">")) {
    return (
      <blockquote className="ds-blockquote">
        <p className="ds-p">
          {renderInlineWithCitations(trimmed.replace(/^>\s?/, ""), undefined)}
        </p>
      </blockquote>
    );
  }
  return <p className="ds-p">{renderInlineWithCitations(trimmed, undefined)}</p>;
});

/**
 * 流式预览专用：按行渲染并用 memo 定型已完成的行，
 * 每次更新只重新计算正在生成的那一行。
 */
export const StreamingBody = React.memo(function StreamingBody({ text }) {
  const lines = String(text || "").split("\n");
  return (
    <div className="ds-body ds-body-streaming">
      {lines.map((line, index) => (
        <StreamingLine key={index} line={line} />
      ))}
    </div>
  );
});
