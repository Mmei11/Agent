import { useCallback, useSyncExternalStore } from "react";
import { StreamingBody } from "./DeepSearchBody.jsx";

// 把 SSE 分片先放进缓冲区，每个动画帧最多提交一次，
// 让 React 只按屏幕刷新节奏更新预览文字。
export function createStreamingStore() {
  let committed = "";
  let pending = "";
  let frame = 0;
  let disposed = false;
  const listeners = new Set();

  const notify = () => {
    for (const listener of listeners) listener();
  };

  const flush = () => {
    frame = 0;
    if (disposed || !pending) return;
    committed += pending;
    pending = "";
    notify();
  };

  const schedule = () => {
    if (frame || disposed) return;
    frame =
      typeof requestAnimationFrame === "function"
        ? requestAnimationFrame(flush)
        : setTimeout(flush, 16);
  };

  return {
    push(delta) {
      if (!delta || disposed) return;
      pending += delta;
      schedule();
    },
    getSnapshot() {
      return committed;
    },
    subscribe(listener) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    dispose() {
      disposed = true;
      if (frame) {
        if (typeof cancelAnimationFrame === "function") {
          cancelAnimationFrame(frame);
        } else {
          clearTimeout(frame);
        }
      }
      frame = 0;
      pending = "";
      listeners.clear();
    },
  };
}

export default function StreamingReply({ store }) {
  const subscribe = useCallback((listener) => store.subscribe(listener), [store]);
  const getSnapshot = useCallback(() => store.getSnapshot(), [store]);
  const text = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
  if (!text) return null;
  return (
    <div className="message-bubble">
      <StreamingBody text={text} />
    </div>
  );
}
