import { useLayoutEffect, useRef, useState } from "react";
import Icon from "./Icon.jsx";

const MODES = {
  health_qa: {
    label: "健康问答",
    placeholder: "描述虚构病例的症状、持续时间，或直接提出健康问题…",
    examples: [
      ["moon", "最近总在半夜醒来，白天很困，怎么办？"],
      ["pulse", "跑步后膝盖外侧疼，需要休息多久？"],
      ["leaf", "每到换季就打喷嚏，怎么区分感冒和过敏？"],
      ["health_qa", "在家测血压，早晚数值不同正常吗？"],
      ["leaf", "久坐后腰背酸痛，平时可以怎么缓解？"],
      ["moon", "睡前喝咖啡会影响多久的睡眠？"],
    ],
  },
  deep_search: {
    label: "深度搜索",
    placeholder: "输入医学问题，检索指南、文献与临床试验…",
    examples: [
      ["book", "指南建议成年人每周运动多长时间？"],
      ["moon", "午睡时长与夜间睡眠质量有什么关系？"],
      ["health_qa", "减少食盐摄入对血压有什么影响？"],
      ["leaf", "有哪些关于花粉过敏预防的研究？"],
      ["pulse", "有氧运动和力量训练对血糖的影响有何不同？"],
      ["book", "如何理解临床试验中的相对风险？"],
    ],
  },
  report: { label: "报告解读", placeholder: "可以补充想了解的指标或问题（选填）…" },
  drug: { label: "药盒识别", placeholder: "可以补充想了解的药盒信息（选填）…" },
};

export const MODE_LABELS = Object.fromEntries(
  Object.entries(MODES).map(([id, item]) => [id, item.label]),
);

export function Examples({ mode, onChoose }) {
  const [page, setPage] = useState(0);
  const examples = MODES[mode]?.examples;
  if (!examples) return null;

  return (
    <section className="examples" aria-labelledby="examples-title">
      <div className="examples-heading">
        <h2 id="examples-title">试试这样问</h2>
        <button
          type="button"
          onClick={() => setPage((page + 1) % Math.ceil(examples.length / 3))}
        >
          <Icon name="refresh" size={15} />
          换一组
        </button>
      </div>
      <div className="example-list" aria-live="polite">
        {examples.slice(page * 3, page * 3 + 3).map(([icon, question]) => (
          <button type="button" key={question} onClick={() => onChoose(question)}>
            <span className="example-icon">
              <Icon name={icon} size={19} />
            </span>
            <span>{question}</span>
            <Icon name="arrow" size={16} />
          </button>
        ))}
      </div>
    </section>
  );
}

function FilePicker({ kind, disabled, onFiles }) {
  const ref = useRef(null);
  const images = kind === "image";
  const pdf = kind === "pdf";
  const title = images ? "上传图片" : pdf ? "上传 PDF" : "上传报告";
  return (
    <>
      <input
        ref={ref}
        type="file"
        hidden
        multiple={!pdf}
        accept={
          pdf
            ? ".pdf,application/pdf"
            : images
              ? "image/jpeg,image/png"
              : "image/jpeg,image/png,.pdf,application/pdf"
        }
        onChange={(event) => {
          onFiles(event.target.files, kind);
          event.target.value = "";
        }}
      />
      <button
        className="file-picker"
        type="button"
        aria-label={title}
        disabled={disabled}
        title={
          images
            ? "JPG / PNG，最多 5 张，每张 10 MB 以内"
            : pdf
              ? "最多 1 份 PDF，20 MB 以内"
              : title
        }
        onClick={() => ref.current?.click()}
      >
        <Icon name={images ? "image" : pdf ? "report" : "upload"} />
        {images ? "图片" : pdf ? "PDF" : title}
      </button>
    </>
  );
}

export default function Composer({
  hero,
  onJump,
  mode,
  onModeChange,
  input,
  setInput,
  composerRef,
  attachments,
  onFiles,
  onRemove,
  onSend,
  error,
  loading,
  restoring,
  uploading,
}) {
  const needsFile = mode === "drug" || mode === "report";
  const requiresUpload = hero && needsFile && !attachments.length;
  const busy = loading || restoring || uploading;
  const canSend =
    !busy && !requiresUpload && (input.trim() || (needsFile && attachments.length));
  const [dragging, setDragging] = useState(false);

  useLayoutEffect(() => {
    const textarea = composerRef.current;
    textarea.style.height = "auto";
    textarea.style.height = textarea.scrollHeight + "px";
  }, [input, composerRef, hero]);

  return (
    <div
      className={
        "composer-zone " +
        (hero ? "composer-hero" : "composer-docked") +
        (dragging ? " dragging" : "")
      }
      onDragOver={(event) => {
        event.preventDefault();
        if (!busy && event.dataTransfer.types.includes("Files")) setDragging(true);
      }}
      onDragLeave={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget)) setDragging(false);
      }}
      onDrop={(event) => {
        event.preventDefault();
        setDragging(false);
        if (!busy) onFiles(event.dataTransfer.files);
      }}
    >
      <div className="entry-tabs" role="group" aria-label="选择任务类型">
        {Object.entries(MODES).map(([id, item]) => (
          <button
            key={id}
            type="button"
            aria-pressed={mode === id}
            className="entry-tab"
            onClick={() => onModeChange(id)}
            disabled={busy}
          >
            <Icon name={id} />
            {item.label}
          </button>
        ))}
      </div>
      {error && (
        <div className="request-error" role="alert">
          {error}
        </div>
      )}
      {requiresUpload && (
        <div className="upload-panel">
          <FilePicker
            kind={mode === "drug" ? "image" : ""}
            onFiles={onFiles}
            disabled={busy}
          />
          <span>
            {mode === "drug"
              ? "拖入或选择药盒照片，最多 5 张"
              : "可混传 5 张图片和 1 份 PDF"}
          </span>
        </div>
      )}
      {attachments.length > 0 && (
        <div className="attachments">
          {attachments.map((file) => (
            <div className="attachment" key={file.file_id}>
              <a
                href={`/files/${file.file_id}`}
                target="_blank"
                rel="noreferrer"
                title={file.filename}
              >
                {file.kind === "image" ? (
                  <img
                    src={`/files/${file.file_id}`}
                    alt={file.filename || "上传图片"}
                  />
                ) : (
                  <>
                    <Icon name="report" />
                    <span>{file.filename || "PDF"}</span>
                  </>
                )}
              </a>
              <button
                type="button"
                disabled={busy}
                onClick={() => onRemove(file.file_id)}
                aria-label={`移除 ${file.filename || file.kind}`}
              >
                ×
              </button>
            </div>
          ))}
        </div>
      )}
      <textarea
        ref={composerRef}
        value={input}
        onChange={(event) => setInput(event.target.value)}
        onKeyDown={(event) => {
          if (
            event.key === "Enter" &&
            !event.shiftKey &&
            !event.nativeEvent.isComposing &&
            event.keyCode !== 229
          ) {
            event.preventDefault();
            if (canSend) onSend();
          }
        }}
        placeholder={
          hero ? (MODES[mode] || MODES.health_qa).placeholder : "继续提问或补充信息…"
        }
        aria-label="输入消息"
        rows={1}
        disabled={loading || restoring}
      />
      <div className="composer-actions">
        {!requiresUpload && (
          <>
            <FilePicker kind="image" onFiles={onFiles} disabled={busy} />
            {mode !== "drug" && (
              <FilePicker kind="pdf" onFiles={onFiles} disabled={busy} />
            )}
          </>
        )}
        {uploading && <span role="status">上传中…</span>}
        {onJump ? (
          <button
            className="jump-button"
            type="button"
            onClick={onJump}
            aria-label="回到底部"
            title="回到底部"
          >
            <Icon name="down" size={16} />
            <span>回到底部</span>
          </button>
        ) : (
          <span className="composer-hint">Enter 发送 · Shift + Enter 换行</span>
        )}
        <button
          className="send-button"
          onClick={() => onSend()}
          disabled={!canSend}
          aria-label="发送消息"
        >
          <Icon name="up" size={22} />
        </button>
      </div>
    </div>
  );
}
