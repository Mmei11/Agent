import { useLayoutEffect, useRef, useState } from "react";

// 新一轮最多滚到提问处。主动上翻后暂停跟随，回到底部才继续跟随输出。
export default function useChatScroll(messageCount, restoring) {
  const streamRef = useRef(null);
  const position = useRef("turn");
  const [showJump, setShowJump] = useState(false);

  function startTurn() {
    position.current = "turn";
  }

  const lastAutoTop = useRef(0);
  function onScroll({ currentTarget: stream }) {
    if (stream.scrollTop === lastAutoTop.current) return;
    lastAutoTop.current = stream.scrollTop;
    const away = stream.scrollHeight - stream.clientHeight - stream.scrollTop > 24;
    setShowJump(away);
    if (!away) position.current = "bottom";
    else position.current = "paused";
  }

  function jumpToEnd() {
    position.current = "bottom";
    const stream = streamRef.current;
    stream.scrollTop = stream.scrollHeight;
    lastAutoTop.current = stream.scrollTop;
    setShowJump(false);
  }

  function jumpToQuestion(index) {
    const stream = streamRef.current;
    const question = stream?.querySelector(`[data-question-index="${index}"]`);
    if (!question) return;
    position.current = "paused";
    stream.scrollTop = Math.max(0, question.offsetTop - 16);
    lastAutoTop.current = stream.scrollTop;
    setShowJump(stream.scrollHeight - stream.clientHeight - stream.scrollTop > 24);
    question.focus({ preventScroll: true });
  }

  useLayoutEffect(() => {
    const stream = streamRef.current;
    if (!messageCount || restoring || !stream) {
      startTurn();
      setShowJump(false);
      return;
    }
    function sync() {
      const bottom = Math.max(0, stream.scrollHeight - stream.clientHeight);
      if (position.current === "turn") {
        const questions = stream.querySelectorAll(".from-user");
        const question = questions[questions.length - 1];
        stream.scrollTop = question
          ? Math.min(bottom, Math.max(0, question.offsetTop - 16))
          : 0;
      } else if (position.current === "bottom") {
        stream.scrollTop = bottom;
      }
      lastAutoTop.current = stream.scrollTop;
      setShowJump(bottom - stream.scrollTop > 24);
    }
    const observer = new ResizeObserver(sync);
    observer.observe(stream);
    observer.observe(stream.firstElementChild);
    sync();
    return () => observer.disconnect();
  }, [messageCount, restoring]);

  return { streamRef, startTurn, showJump, jumpToEnd, jumpToQuestion, onScroll };
}
