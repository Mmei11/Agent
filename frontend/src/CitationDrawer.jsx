import { useEffect, useRef, useState } from "react";

/**
 * 蚂蚁阿福风格右侧「引用资料(N)」独立抽屉：
 * - 点击顶部汇总条或正文 [N] 角标时打开；
 * - 自动定位并展开对应编号的文献引用段落。
 */
export default function CitationDrawer({
  citations = [],
  activeIndex = null,
  onClose,
}) {
  const [expandedMap, setExpandedMap] = useState({});
  const itemRefs = useRef({});

  useEffect(() => {
    if (!activeIndex) return;
    setExpandedMap((prev) => ({ ...prev, [activeIndex]: true }));
    const el = itemRefs.current[activeIndex];
    if (el) {
      el.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }, [activeIndex]);

  if (!citations.length) return null;

  return (
    <aside className="ds-drawer" aria-label="引用资料">
      <div className="ds-drawer-header">
        <h3>引用资料 ({citations.length})</h3>
        <button
          type="button"
          className="ds-drawer-close"
          onClick={onClose}
          aria-label="关闭引用资料"
        >
          ×
        </button>
      </div>

      <div className="ds-drawer-list">
        {citations.map((item, idx) => {
          const num = item.index || idx + 1;
          const isActive = activeIndex === num;
          const isExpanded = Boolean(expandedMap[num]);

          return (
            <div
              key={num}
              ref={(el) => {
                itemRefs.current[num] = el;
              }}
              className={`ds-drawer-card ${isActive ? "is-active" : ""}`}
            >
              <div className="ds-drawer-card-title">
                <span className="ds-drawer-num">{num}.</span>
                {item.tag && <span className="ds-drawer-tag">{item.tag}</span>}
                <span className="ds-drawer-name">{item.title}</span>
              </div>

              <div className="ds-drawer-meta">
                <span>{item.source}</span>
                {item.identifiers?.length > 0 && (
                  <span className="ds-drawer-ids">
                    {item.identifiers.join(" · ")}
                  </span>
                )}
              </div>

              {item.snippet && (
                <div className="ds-drawer-snippet-wrap">
                  <button
                    type="button"
                    className="ds-drawer-snippet-toggle"
                    onClick={() =>
                      setExpandedMap((prev) => ({ ...prev, [num]: !prev[num] }))
                    }
                  >
                    <span>引用段落</span>
                    <span>{isExpanded ? "▴" : "▾"}</span>
                  </button>
                  {isExpanded && (
                    <div className="ds-drawer-snippet">{item.snippet}</div>
                  )}
                </div>
              )}
            </div>
          );
        })}
      </div>
    </aside>
  );
}
