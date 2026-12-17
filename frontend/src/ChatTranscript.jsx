import { useRef, useState } from "react";

function QuestionIndex({ questions, onJump }) {
  const railRef = useRef(null);
  const [preview, setPreview] = useState(null);

  function showQuestion(index, marker) {
    const rail = railRef.current.getBoundingClientRect();
    const mark = marker.getBoundingClientRect();
    setPreview({ index, top: mark.top + mark.height / 2 - rail.top });
  }

  const question = preview && questions[preview.index];

  return (
    <nav
      className="question-index"
      aria-label="当前会话的提问定位"
      ref={railRef}
      onPointerLeave={() => setPreview(null)}
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget)) setPreview(null);
      }}
      onKeyDown={(event) => {
        if (event.key === "Escape") setPreview(null);
      }}
    >
      <ol className="question-markers" onScroll={() => setPreview(null)}>
        {questions.map(({ messageIndex, text }, index) => {
          const distance = question ? Math.abs(preview.index - index) : Infinity;
          return (
            <li key={messageIndex}>
              <button
                type="button"
                className="question-marker"
                data-distance={distance <= 3 ? distance : undefined}
                aria-label={`跳到第 ${index + 1} 条提问：${text}`}
                onPointerEnter={(event) => {
                  if (event.pointerType !== "touch") {
                    showQuestion(index, event.currentTarget);
                  }
                }}
                onFocus={(event) => showQuestion(index, event.currentTarget)}
                onClick={() => {
                  setPreview(null);
                  onJump(messageIndex);
                }}
              >
                <span aria-hidden="true" />
              </button>
            </li>
          );
        })}
      </ol>
      {question && (
        <div
          className="question-preview"
          aria-hidden="true"
          style={{ "--question-preview-top": `${preview.top}px` }}
        >
          <p>
            <span>{question.text}</span>
          </p>
        </div>
      )}
    </nav>
  );
}

export default function ChatTranscript({
  children,
  messages,
  restoring,
  streamRef,
  onScroll,
  onJump,
}) {
  const questions = restoring
    ? []
    : messages.flatMap((message, messageIndex) => {
        if (message.role !== "user") return [];
        const text =
          message.text?.trim() ||
          message.attachments
            ?.map((file) => file.filename)
            .filter(Boolean)
            .join("、") ||
          "已发送的附件";
        return [{ messageIndex, text }];
      });

  return (
    <div className="chat-transcript">
      {questions.length > 0 && <QuestionIndex questions={questions} onJump={onJump} />}
      <div
        className="chat-stream"
        ref={streamRef}
        onScroll={onScroll}
        role="log"
        aria-live="polite"
        aria-relevant="additions text"
      >
        {children}
      </div>
    </div>
  );
}
