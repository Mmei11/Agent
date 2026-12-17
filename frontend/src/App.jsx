import { useCallback, useEffect, useRef, useState } from "react";
import AuthScreen, {
  INVITE_ONLY,
  InviteScreen,
  claimSession,
  fetchCurrentUser,
  logoutUser,
} from "./Auth.jsx";
import { EmailVerifyPanel } from "./AccountSecurity.jsx";
import HistoryDrawer from "./HistoryDrawer.jsx";
import PrivacyPanel from "./Privacy.jsx";
import ThinkingTimeline from "./ThinkingTimeline.jsx";
import DeepSearchBody, { ReplyInline } from "./DeepSearchBody.jsx";
import StreamingReply, { createStreamingStore } from "./StreamingReply.jsx";
import CitationDrawer from "./CitationDrawer.jsx";
import Composer, { Examples, MODE_LABELS } from "./Composer.jsx";
import ChatTranscript from "./ChatTranscript.jsx";
import Icon from "./Icon.jsx";
import sprigUrl from "./sprig.svg";
import useChatScroll from "./useChatScroll.js";
import BrandLogo from "./BrandLogo.jsx";

const USER_QUESTION_START =
  /^(?:(?:如果|假如|要是|按|按照|根据|就|像|对|对于|以)\s*)?我/;

// 后端 SSE 事件里的节点名 → 用户可读的进度文案。
const NODE_LABELS = {
  intake: "提取关键信息",
  risk_check: "检查安全边界",
  decision: "规划下一步",
  tool: "检索知识库",
  followup: "生成追问",
  output: "整理结果",
  answer: "整理回答",
  general_answer: "整理回答",
};

// 面向使用者展示结构化记忆，省略导出文本中的会话 ID 和调试接口。
function SessionMemory({ data }) {
  const {
    summary,
    details = [],
    open_questions: questions = [],
    recent_topic: topic,
  } = data;
  if (!summary && !topic && !details.length && !questions.length) {
    return <p className="muted">还没有可展示的记忆。</p>;
  }
  return (
    <div className="memory-details">
      {topic && (
        <>
          <h3>最近话题</h3>
          <p>{topic}</p>
        </>
      )}
      {summary && (
        <>
          <h3>更早对话摘要</h3>
          <p>{summary}</p>
        </>
      )}
      {details.length > 0 && (
        <>
          <h3>记住的细节</h3>
          <ul>
            {details.map((item, index) => (
              <li key={index}>
                {item.turn ? `第 ${item.turn} 轮 · ` : ""}
                {item.text}
              </li>
            ))}
          </ul>
        </>
      )}
      {questions.length > 0 && (
        <>
          <h3>待补充的信息</h3>
          <ul>
            {questions.map((question, index) => (
              <li key={index}>{question}</li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}

const EVENT_LABELS = {
  user_message: "提问",
  assistant_message: "回答",
  tool_call: "调用工具",
  tool_result: "工具结果",
  task_state: "任务状态",
};

// 浏览器只缓存会话 ID 和保存时间。完整对话与问诊状态保存在后端数据库中。
const SESSION_KEY = "consultation_demo_session";
const SESSION_TTL = 30 * 60 * 1000;

const MODE_DEFAULTS = {
  report: "请解读这份报告",
  drug: "请识别这个药盒",
};

// 页面刷新时尝试找回最近 30 分钟的会话，同时兼容旧版的缓存键名。
function loadSession() {
  try {
    const item = JSON.parse(localStorage.getItem(SESSION_KEY) || "null");
    if (item?.id && Date.now() - item.savedAt < SESSION_TTL) return item.id;
  } catch {
    /* 无效缓存 */
  }
  localStorage.removeItem(SESSION_KEY);
  const legacyId = localStorage.getItem("session_id");
  const legacyTime = Number(localStorage.getItem("session_ts"));
  localStorage.removeItem("session_id");
  localStorage.removeItem("session_ts");
  if (legacyId && legacyTime && Date.now() - legacyTime < SESSION_TTL) {
    saveSession(legacyId);
    return legacyId;
  }
  return null;
}

// 每次成功请求后刷新保存时间，让仍在使用的会话继续保持可恢复。
function saveSession(id, branchId = "main") {
  localStorage.setItem(
    SESSION_KEY,
    JSON.stringify({ id, branchId, savedAt: Date.now() }),
  );
}
function sessionPath(id, branchId, suffix = "") {
  return `/sessions/${encodeURIComponent(id)}${suffix}?branch_id=${encodeURIComponent(branchId)}`;
}

function clearSession() {
  localStorage.removeItem(SESSION_KEY);
}

// 免费实例休眠后，旧 Cookie 对应的工作区可能已经不存在。
function checkWorkspace(response) {
  if (INVITE_ONLY && response.status === 401) {
    clearSession();
    window.location.replace("/");
  }
}

// 统一处理 JSON 响应，并保留 HTTP 状态码供发送逻辑判断失效会话。
async function requestJson(url, options) {
  const response = await fetch(url, options);
  checkWorkspace(response);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.detail || "请求失败，请稍后重试");
    error.status = response.status;
    throw error;
  }
  return data;
}

// 首条消息先建空会话，再走 /stream；后续消息直接在已有会话上流式处理。
function createEmptySession() {
  return requestJson("/sessions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ initial_message: "" }),
  });
}

// 把一帧 SSE 文本解析成 {event, data}；注释行是服务端心跳，直接跳过。
function parseFrame(frame) {
  let event = "message";
  let data = null;
  for (const line of frame.split("\n")) {
    if (line.startsWith(":")) continue;
    if (line.startsWith("event:")) event = line.slice(6).trim();
    else if (line.startsWith("data:")) data = JSON.parse(line.slice(5).trim());
  }
  return data ? { event, data } : null;
}

// 读取 /stream 的 SSE 响应：进度事件交给 onNode，最终结果作为返回值。
async function streamMessage(sessionId, message, onNode, options = {}) {
  const response = await fetch(
    "/sessions/" + encodeURIComponent(sessionId) + "/stream",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        message,
        mode: options.mode || "health_qa",
        attachment_ids: options.attachmentIds || [],
        branch_id: options.branchId || "main",
      }),
    },
  );
  checkWorkspace(response);
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    const error = new Error(data.detail || "请求失败，请稍后重试");
    error.status = response.status;
    throw error;
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let result = null;

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      // 浏览器可能把 \r\n 拆在两个分片里，统一成 \n 后再找空行分隔。
      buffer = (buffer + decoder.decode(value, { stream: true })).replace(
        /\r\n/g,
        "\n",
      );
      let index;
      while ((index = buffer.indexOf("\n\n")) >= 0) {
        const frame = parseFrame(buffer.slice(0, index));
        buffer = buffer.slice(index + 2);
        if (!frame) continue;
        if (frame.event === "node") {
          onNode?.(frame.data);
        } else if (frame.event === "thinking") {
          options.onThinking?.(frame.data);
        } else if (frame.event === "chunk") {
          options.onChunk?.(frame.data?.delta || "");
        } else if (frame.event === "result") {
          result = frame.data;
        } else if (frame.event === "error") {
          const error = new Error(frame.data.detail || "本轮处理失败，请重试");
          error.retryable = true;
          throw error;
        }
      }
    }
  } catch (streamError) {
    // 出错时主动断开连接；后端仍会把本轮跑完并落库。
    try {
      await reader.cancel();
    } catch {
      /* 连接可能已关闭 */
    }
    throw streamError;
  }

  if (!result) throw new Error("连接中断，请重试");
  return result;
}

export default function App() {
  // undefined = 正在确认登录态；null = 未登录；对象 = 已登录用户。
  const [user, setUser] = useState(undefined);
  // React state 会触发界面更新：会话 ID、消息、后端状态和输入框内容分别保存。
  const [sessionId, setSessionId] = useState(loadSession);
  const [messages, setMessages] = useState([]);
  const [state, setState] = useState(null);
  const [input, setInput] = useState("");
  const [historyOpen, setHistoryOpen] = useState(false);
  const [narrow, setNarrow] = useState(
    () => window.matchMedia("(max-width: 980px)").matches,
  );
  const [privacyOpen, setPrivacyOpen] = useState(false);
  const [verifyOpen, setVerifyOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [restoring, setRestoring] = useState(Boolean(sessionId));
  const [error, setError] = useState("");
  // 流式进度和已完成轮次的折叠记录。
  const [thinkingSteps, setThinkingSteps] = useState([]);
  const [thinkingHistory, setThinkingHistory] = useState({});
  const [liveThinking, setLiveThinking] = useState(null);
  const [drawerCitations, setDrawerCitations] = useState(null);
  const [activeCiteIndex, setActiveCiteIndex] = useState(null);
  const [liveStore, setLiveStore] = useState(null);
  const liveStoreRef = useRef(null);
  // 反馈提交状态："" → submitting → done / error
  const [feedbackStatus, setFeedbackStatus] = useState("");
  // 记忆弹层：打开时才请求，避免每轮都拉一次。
  const [memoryOpen, setMemoryOpen] = useState(false);
  const [memoryData, setMemoryData] = useState(null);
  const [memoryLoading, setMemoryLoading] = useState(false);
  const [memoryError, setMemoryError] = useState("");
  // R4：事件日志与分支状态
  const [branches, setBranches] = useState([]);
  const [activeBranchId, setActiveBranchId] = useState("main");
  const [branchEvents, setBranchEvents] = useState([]);
  const [branchModalOpen, setBranchModalOpen] = useState(false);
  const [branchLoading, setBranchLoading] = useState(false);
  const [branchError, setBranchError] = useState("");
  const [branchNotice, setBranchNotice] = useState("");
  const [pendingBranchEvent, setPendingBranchEvent] = useState(null);
  const [branchTitleInput, setBranchTitleInput] = useState("");
  const [creatingBranch, setCreatingBranch] = useState(false);
  // 四入口：当前模式、已上传附件、上传状态。
  const [mode, setMode] = useState("health_qa");
  const [attachments, setAttachments] = useState([]);
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState("");

  const busy = useRef(false);
  const composerRef = useRef(null);
  const accountDialog = useRef(null);
  const modeDialog = useRef(null);
  const [pendingMode, setPendingMode] = useState(null);
  const hasConversation = messages.length > 0 || restoring;
  const { streamRef, startTurn, showJump, jumpToEnd, jumpToQuestion, onScroll } =
    useChatScroll(messages.length, restoring, loading);

  // 先确认登录态；Cookie 无效时后端返回 401，前端展示登录页。
  useEffect(() => {
    let cancelled = false;
    fetchCurrentUser()
      .then((data) => {
        if (!cancelled) setUser(data);
      })
      .catch(() => {
        if (!cancelled) setUser(null);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  // 桌面端历史在侧栏内展开；窄屏继续使用右侧抽屉。
  useEffect(() => {
    const query = window.matchMedia("(max-width: 980px)");
    const onChange = (event) => {
      setNarrow(event.matches);
      if (event.matches) setHistoryOpen(false);
    };
    query.addEventListener("change", onChange);
    return () => query.removeEventListener("change", onChange);
  }, []);

  // 登录后把本机上的游客会话归到账号；失败不影响继续使用。
  useEffect(() => {
    if (INVITE_ONLY || !user || !sessionId) return;
    claimSession(sessionId).catch(() => {});
    // 只在登录状态变化时认领一次，之后由服务端记录归属。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [user]);

  // 首次进入页面时，用缓存的 ID 从后端恢复完整会话。
  useEffect(() => {
    if (!user || !sessionId) return;
    let cancelled = false;
    let branchId = "main";
    try {
      const cached = JSON.parse(localStorage.getItem(SESSION_KEY) || "null");
      if (cached?.id === sessionId && cached.branchId) branchId = cached.branchId;
    } catch {
      clearSession();
    }
    requestJson(sessionPath(sessionId, branchId))
      .catch((err) => {
        if (err.status === 404 && branchId !== "main")
          return requestJson(sessionPath(sessionId, "main"));
        throw err;
      })
      .then((data) => {
        if (cancelled) return;
        setState(data);
        setMode(data.entry_mode || "health_qa");
        // 新接口返回完整 conversation；旧接口才需要用最近一条回复兜底。
        const legacyReply = data.rendered_text || data.asked_questions?.at(-1);
        setMessages(
          data.conversation?.length
            ? data.conversation
            : legacyReply
              ? [{ role: "agent", text: legacyReply }]
              : [],
        );
        setActiveBranchId(data.branch_id);
        saveSession(sessionId, data.branch_id);
      })
      .catch(() => {
        if (cancelled) return;
        clearSession();
        setSessionId(null);
      })
      .finally(() => {
        if (!cancelled) setRestoring(false);
      });
    return () => {
      // 组件卸载后忽略尚未返回的请求，避免旧响应覆盖当前页面。
      cancelled = true;
    };
    // 仅在登录后恢复一次；之后使用每次请求的完整响应。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [user]);

  // 切换或新建会话时关闭记忆弹层与分支弹层，避免显示上一段会话的内容。
  useEffect(() => {
    setMemoryOpen(false);
    setMemoryData(null);
    setMemoryError("");
    setBranchModalOpen(false);
    setPendingBranchEvent(null);
    setBranchError("");
    setBranchNotice("");
    setActiveBranchId("main");
    setBranches([]);
    setBranchEvents([]);
  }, [sessionId]);

  const eventRequest = useRef(0);
  const refreshBranchesAndEvents = useCallback(
    async (targetSessionId = sessionId, targetBranchId = activeBranchId) => {
      if (!targetSessionId) return;
      const request = ++eventRequest.current;
      try {
        const query = targetBranchId
          ? `?branch_id=${encodeURIComponent(targetBranchId)}`
          : "";
        const data = await requestJson(
          `/sessions/${encodeURIComponent(targetSessionId)}/events${query}`,
        );
        if (request !== eventRequest.current) return;
        setBranches(data.branches || []);
        setBranchEvents(data.events || []);
      } catch {
        // 事件日志查询失败不阻断主流程
      }
    },
    [sessionId, activeBranchId],
  );

  useEffect(() => {
    if (!sessionId || restoring) return;
    refreshBranchesAndEvents(sessionId, activeBranchId);
  }, [sessionId, activeBranchId, restoring, refreshBranchesAndEvents]);

  useEffect(() => {
    if (!memoryOpen && !branchModalOpen && !pendingBranchEvent) return;
    function onKeyDown(event) {
      if (event.key !== "Escape" || creatingBranch) return;
      if (pendingBranchEvent) setPendingBranchEvent(null);
      else if (branchModalOpen) setBranchModalOpen(false);
      else setMemoryOpen(false);
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [memoryOpen, branchModalOpen, pendingBranchEvent, creatingBranch]);

  // 所有 Hook 都已声明完毕，可以按登录态切换整页内容。
  if (user === undefined) {
    return (
      <div className="auth-splash" role="status">
        <span className="brand-mark">
          <BrandLogo size={20} />
        </span>
        <span>正在确认登录状态…</span>
      </div>
    );
  }
  if (!user && INVITE_ONLY) {
    return (
      <InviteScreen
        onAuthed={(guest) => {
          clearSession();
          setSessionId(null);
          setRestoring(false);
          setUser(guest);
        }}
      />
    );
  }
  if (!user) return <AuthScreen onAuthed={setUser} />;

  if (user.consent_required) {
    return (
      <div className="privacy-gate-screen">
        <div className="brand">
          <span className="brand-mark">
            <BrandLogo size={20} />
          </span>
          <span>
            Consult<span className="brand-light">/Lab</span>
          </span>
        </div>
        <p>开始问诊前，请先阅读并同意隐私说明。</p>
        <PrivacyPanel open user={user} onConsented={setUser} onClose={() => {}} />
      </div>
    );
  }

  // 下列值都从后端状态推导，供页面展示，不参与后端问诊决策。
  const result = state?.final_result || {};
  const hasResult = Boolean(result.status);
  const isRisk = result.status === "risk_route";
  const pendingQuestion = state?.pending_question || null;
  const suggestedReplies = state?.suggested_replies || [];
  const lastAgentMessage = [...messages].reverse().find((m) => m.role === "agent");
  const savedFollowUps =
    state?.respond_message?.follow_up_prompts ||
    lastAgentMessage?.follow_up_prompts ||
    [];
  // 历史会话可能还保留省略主语的问法。按钮与实际发送共用同一句。
  const followUpPrompts = savedFollowUps
    .map((prompt) => prompt.trim())
    .filter(Boolean)
    .map((prompt) =>
      USER_QUESTION_START.test(prompt) ? prompt : `按我描述的情况，${prompt}`,
    );
  const phase = isRisk
    ? "风险分流"
    : pendingQuestion || (mode === "health_qa" && !hasResult)
      ? "等待补充"
      : "本轮已完成";

  // 上传前先确保有会话：后端用 session_id 做游客文件的归属校验。
  async function ensureSession() {
    if (sessionId) return sessionId;
    const data = await createEmptySession();
    setSessionId(data.session_id);
    saveSession(data.session_id);
    return data.session_id;
  }

  function handleModeChange(nextMode) {
    if (nextMode === mode || loading || restoring || uploading) return;
    if (messages.length || attachments.length) {
      setPendingMode(nextMode);
      modeDialog.current.showModal();
      return;
    }
    applyMode(nextMode);
  }

  function applyMode(nextMode) {
    handleReset({ keepInput: true });
    setMode(nextMode);
    requestAnimationFrame(() => composerRef.current?.focus({ preventScroll: true }));
  }

  async function handleFiles(fileList, expectedKind = "") {
    const files = Array.from(fileList || []);
    if (!files.length || uploading || loading || restoring) return;
    const isPdf = (file) =>
      file.type === "application/pdf" || file.name.toLowerCase().endsWith(".pdf");
    const pdfs = files.filter(isPdf);
    const images = files.filter((file) => !isPdf(file));

    if (expectedKind === "image" && pdfs.length) {
      setUploadError("图片入口只支持 jpg、png、jpeg");
      return;
    }
    if (expectedKind === "pdf" && images.length) {
      setUploadError("PDF 入口只支持 pdf 文件");
      return;
    }

    if (mode === "drug") {
      if (pdfs.length) {
        setUploadError("药盒识别只接受图片");
        return;
      }
      if (attachments.length + files.length > 5) {
        setUploadError("药盒图片最多 5 张");
        return;
      }
    } else {
      // 报告解读 / 健康问答 / 深度搜索：图片最多 5 张 + PDF 最多 1 份，支持混合上传。
      const existingImages = attachments.filter((item) => item.kind === "image").length;
      const existingPdfs = attachments.filter((item) => item.kind === "pdf").length;
      if (existingImages + images.length > 5) {
        setUploadError("图片最多 5 张");
        return;
      }
      if (existingPdfs + pdfs.length > 1) {
        setUploadError("PDF 最多 1 份");
        return;
      }
    }

    for (const file of files) {
      const limit = isPdf(file) ? 20 : 10;
      if (file.size > limit * 1024 * 1024) {
        setUploadError(`${file.name} 超过 ${limit}MB 限制`);
        return;
      }
    }

    setError("");
    setUploading(true);
    setUploadError("");
    try {
      const activeId = await ensureSession();
      for (const file of files) {
        const form = new FormData();
        form.append("file", file);
        form.append("session_id", activeId);
        form.append("purpose", mode);
        const response = await fetch("/files", { method: "POST", body: form });
        checkWorkspace(response);
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.detail || "上传失败，请重试");
        setAttachments((items) => [...items, data]);
      }
    } catch (uploadRequestError) {
      setUploadError(uploadRequestError.message || "上传失败，请重试");
    } finally {
      setUploading(false);
    }
  }

  async function removeAttachment(fileId) {
    setAttachments((items) => items.filter((item) => item.file_id !== fileId));
    try {
      await fetch(
        "/files/" +
          encodeURIComponent(fileId) +
          "?session_id=" +
          encodeURIComponent(sessionId || ""),
        { method: "DELETE" },
      );
    } catch {
      /* 删除失败不影响本地移除 */
    }
  }

  // raw 是待发送文字。
  async function handleSend(raw = input) {
    const needsAttachment = mode === "report" || mode === "drug";
    const mustHaveAttachment = needsAttachment && messages.length === 0;
    const defaultMessage = MODE_DEFAULTS[mode] || "";
    const message = (raw.trim() || defaultMessage).trim();
    if (mustHaveAttachment && !attachments.length) {
      setError("请先上传文件，再发送。");
      return;
    }
    // restoring 时还没确定旧会话状态；busy 在 React 重新渲染前就能阻止重复发送。
    if (!message || busy.current || restoring || uploading) return;
    startTurn();
    busy.current = true;
    setLoading(true);
    setError("");
    setUploadError("");
    setInput("");
    setAttachments([]);
    setFeedbackStatus("");
    // 已有结果时继续发送，后端会回答追问；没有会话才新建。
    const startNew = !sessionId;
    const previousMessages = messages;
    const previousState = state;
    const previousSessionId = sessionId;
    const previousAttachments = attachments;
    const optimisticUser = {
      role: "user",
      text: message,
      mode,
      attachments: attachments.length ? attachments : [],
    };
    // 先在界面显示用户消息，减少等待感；失败时会恢复原来的内容。
    if (startNew) {
      setMessages([optimisticUser]);
      setState(null);
    } else {
      setMessages((items) => [...items, optimisticUser]);
    }
    const streamOptions = {
      mode,
      attachmentIds: attachments.map((item) => item.file_id),
      branchId: activeBranchId,
    };

    // 流式进度：记录每个节点的起止时间与摘要，形成可视化思考链。
    let capturedSteps = [];
    const turnStartedAt = Date.now();
    setThinkingSteps([]);
    const onNode = (event) => {
      const now = Date.now();
      if (event.phase === "start") {
        const nextSteps = [
          ...capturedSteps.map((item) =>
            item.status === "running"
              ? { ...item, status: "done", durationMs: now - item.startedAt }
              : item,
          ),
          {
            node: event.node,
            label: NODE_LABELS[event.node] || event.node,
            status: "running",
            summary: "",
            startedAt: now,
            durationMs: 0,
          },
        ];
        capturedSteps = nextSteps;
        setThinkingSteps(nextSteps);
      } else if (event.phase === "end") {
        let matched = false;
        const nextSteps = [...capturedSteps];
        for (let i = nextSteps.length - 1; i >= 0; i -= 1) {
          if (nextSteps[i].node === event.node && nextSteps[i].status === "running") {
            nextSteps[i] = {
              ...nextSteps[i],
              status: event.ok === false ? "error" : "done",
              summary: event.summary || nextSteps[i].summary,
              durationMs: now - nextSteps[i].startedAt,
            };
            matched = true;
            break;
          }
        }
        if (!matched) {
          nextSteps.push({
            node: event.node,
            label: NODE_LABELS[event.node] || event.node,
            status: event.ok === false ? "error" : "done",
            summary: event.summary || "",
            startedAt: now,
            durationMs: 0,
          });
        }
        capturedSteps = nextSteps;
        setThinkingSteps(nextSteps);
      }
    };
    const store = createStreamingStore();
    liveStoreRef.current = store;
    setLiveStore(store);
    setLiveThinking(null);
    const streamWithChunk = {
      ...streamOptions,
      onThinking: (payload) => {
        setLiveThinking((prev) => ({ ...(prev || {}), ...payload }));
      },
      onChunk: (delta) => {
        store.push(delta);
      },
    };

    let activeId = startNew ? null : sessionId;
    try {
      let data;
      if (startNew) {
        // 选择预设案例或重新开始后，不能把旧会话的风险状态带到新会话。
        activeId = (await createEmptySession()).session_id;
        setSessionId(activeId);
        saveSession(activeId);
        data = await streamMessage(activeId, message, onNode, streamWithChunk);
      } else {
        try {
          data = await streamMessage(activeId, message, onNode, streamWithChunk);
        } catch (requestError) {
          // 本地缓存对应的主线会话已不存在时，以当前输入创建新会话。
          if (requestError.status !== 404 || activeBranchId !== "main")
            throw requestError;
          clearSession();
          activeId = (await createEmptySession()).session_id;
          setSessionId(activeId);
          saveSession(activeId);
          data = await streamMessage(activeId, message, onNode, streamWithChunk);
        }
      }
      // 用后端返回的完整记录原地替换刚才的流式预览，保持前后端一致。
      store.dispose();
      if (liveStoreRef.current === store) liveStoreRef.current = null;
      setLiveStore(null);
      setSessionId(data.session_id);
      saveSession(data.session_id, data.branch_id);
      setState(data);
      setMode(data.entry_mode || mode);
      if (startNew) {
        setThinkingHistory({});
        setDrawerCitations(null);
        setActiveCiteIndex(null);
      }
      const nextConversation = data.conversation || [];
      setMessages(nextConversation);
      refreshBranchesAndEvents(data.session_id, activeBranchId);
      if (capturedSteps.length > 0 && nextConversation.length > 0) {
        const finalizedSteps = capturedSteps.map((item) =>
          item.status === "running"
            ? { ...item, status: "done", durationMs: Date.now() - item.startedAt }
            : item,
        );
        const targetIndex = nextConversation.length - 1;
        const totalMs = Date.now() - turnStartedAt;
        setThinkingHistory((prev) => ({
          ...(startNew ? {} : prev),
          [targetIndex]: { steps: finalizedSteps, totalMs },
        }));
      }
    } catch (requestError) {
      // 流式连接失败时，后端可能已经把本轮跑完；先尝试从服务端恢复真实状态。
      let recovered = null;
      if (activeId) {
        try {
          recovered = await requestJson(sessionPath(activeId, activeBranchId));
        } catch {
          /* 会话确实不可用，退回本地快照 */
        }
      }
      if (recovered) {
        setSessionId(activeId);
        saveSession(activeId, recovered.branch_id);
        setState(recovered);
        setMessages(
          recovered.conversation?.length ? recovered.conversation : previousMessages,
        );
      } else {
        setSessionId(previousSessionId);
        setMessages(previousMessages);
        setState(previousState);
        setAttachments(previousAttachments);
      }
      // 请求失败：把文字放回输入框，方便用户重试。
      setInput(message);
      setError(requestError.message || "连接失败，请稍后重试。");
    } finally {
      busy.current = false;
      setLoading(false);
      setThinkingSteps([]);
      setLiveThinking(null);
      store.dispose();
      if (liveStoreRef.current === store) liveStoreRef.current = null;
      setLiveStore(null);
    }
  }

  // 只清空当前前端视图与本地缓存；后端会话保留，历史里还能找回。
  function handleReset({ keepInput = false } = {}) {
    if (busy.current || restoring || uploading) return;
    setThinkingHistory({});
    setDrawerCitations(null);
    clearSession();
    setSessionId(null);
    setState(null);
    setMessages([]);
    if (!keepInput) setInput("");
    setAttachments([]);
    setUploadError("");
    setError("");
    setFeedbackStatus("");
    setActiveBranchId("main");
    setBranches([]);
    setBranchEvents([]);
    setBranchNotice("");
  }

  // 从历史列表打开会话：只恢复读取，不新建。
  async function openHistorySession(id) {
    if (busy.current || loading || restoring || uploading) return;
    if (id === sessionId) {
      setHistoryOpen(false);
      return;
    }
    setRestoring(true);
    setError("");
    try {
      const data = await requestJson("/sessions/" + encodeURIComponent(id));
      setInput("");
      setUploadError("");
      setThinkingHistory({});
      setDrawerCitations(null);
      startTurn();
      setSessionId(id);
      saveSession(id);
      setActiveBranchId("main");
      setState(data);
      setMode(data.entry_mode || "health_qa");
      setAttachments([]);
      setMessages(data.conversation?.length ? data.conversation : []);
      setFeedbackStatus("");
      if (narrow) setHistoryOpen(false);
    } catch (requestError) {
      // 会话已被删除或本地缓存过期：回到空对话，不把 404 当成异常横幅。
      if (requestError?.status === 404) {
        clearSession();
        setSessionId(null);
        setState(null);
        setMessages([]);
      } else {
        setError("会话加载失败，请稍后重试。");
      }
    } finally {
      setRestoring(false);
    }
  }

  // 删除的是当前会话时，本地也要立刻清空，避免还显示已删除的内容。
  function handleHistoryDeleted(id) {
    if (id !== sessionId) return;
    handleReset();
  }

  // 退出登录：吊销令牌并清掉本地视图；历史记录留在账号里，下次登录还能看到。
  async function handleLogout() {
    if (busy.current || restoring || uploading) return;
    await logoutUser();
    handleReset();
    if (INVITE_ONLY) {
      window.location.replace("/");
      return;
    }
    setHistoryOpen(false);
    setUser(null);
  }

  // 提交本轮反馈；同一会话同一轮重复提交由后端覆盖。
  async function submitFeedback(rating) {
    if (!sessionId || feedbackStatus === "sending" || feedbackStatus === "done") return;
    setFeedbackStatus("sending");
    try {
      await requestJson("/sessions/" + encodeURIComponent(sessionId) + "/feedback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ rating, branch_id: activeBranchId }),
      });
      setFeedbackStatus("done");
    } catch {
      setFeedbackStatus("error");
    }
  }

  // 打开分支管理弹窗
  async function openBranchModal() {
    if (!sessionId) return;
    setBranchModalOpen(true);
    setBranchLoading(true);
    setBranchError("");
    try {
      const query = activeBranchId
        ? `?branch_id=${encodeURIComponent(activeBranchId)}`
        : "";
      const data = await requestJson(
        `/sessions/${encodeURIComponent(sessionId)}/events${query}`,
      );
      setBranches(data.branches || []);
      setBranchEvents(data.events || []);
    } catch (err) {
      setBranchError(err.message || "读取分支与事件失败，请稍后重试。");
    } finally {
      setBranchLoading(false);
    }
  }

  async function handleCreateBranch(eventId, customTitle = "") {
    if (!sessionId || !eventId || creatingBranch || restoring || busy.current) return;
    setCreatingBranch(true);
    setBranchError("");
    try {
      const res = await requestJson(
        `/sessions/${encodeURIComponent(sessionId)}/branch`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            parent_event_id: eventId,
            title: customTitle.trim(),
          }),
        },
      );
      const newBranch = res.branch;
      const replay = res.replay_state;
      if (newBranch?.branch_id) {
        await switchBranch(newBranch.branch_id);
      }
      setPendingBranchEvent(null);
      setBranchTitleInput("");
      setBranchNotice(
        replay?.pending_question
          ? `已切换到分支「${newBranch?.title || newBranch?.branch_id}」`
          : `已开启分支「${newBranch?.title || newBranch?.branch_id}」（未继承后续追问状态）`,
      );
    } catch (err) {
      setBranchError(err.message || "创建分支失败，请稍后重试。");
    } finally {
      setCreatingBranch(false);
    }
  }

  async function switchBranch(branchId) {
    setRestoring(true);
    try {
      const data = await requestJson(sessionPath(sessionId, branchId));
      startTurn();
      setState(data);
      setMessages(data.conversation || []);
      setMode(data.entry_mode || "health_qa");
      setActiveBranchId(branchId);
      saveSession(sessionId, branchId);
      setBranchEvents([]);
      setThinkingHistory({});
      setDrawerCitations(null);
      setActiveCiteIndex(null);
      setFeedbackStatus("");
      setAttachments([]);
      setInput("");
      setError("");
      setUploadError("");
      setMemoryOpen(false);
      setMemoryData(null);
    } finally {
      setRestoring(false);
    }
  }

  async function handleSelectBranch(branchId) {
    if (busy.current || restoring || creatingBranch || activeBranchId === branchId)
      return;
    setBranchError("");
    try {
      await switchBranch(branchId);
      setBranchNotice(`当前查看分支：${branchId}`);
    } catch (err) {
      setBranchError(err.message || "切换分支失败，请稍后重试。");
    }
  }

  // 将当前分支中的 user_message / assistant_message 事件按顺序映射到消息列表
  const messageEventIds = (() => {
    const userEvents = branchEvents.filter((ev) => ev.type === "user_message");
    const agentEvents = branchEvents.filter((ev) => ev.type === "assistant_message");
    let uIdx = 0;
    let aIdx = 0;
    return messages.map((msg) => {
      if (msg.role === "user") {
        const ev = userEvents[uIdx] || null;
        uIdx += 1;
        return ev;
      }
      const ev = agentEvents[aIdx] || null;
      aIdx += 1;
      return ev;
    });
  })();

  const activeBranchObj = branches.find((b) => b.branch_id === activeBranchId);

  // 打开记忆导出视图：只读请求，不改变会话状态。
  async function openMemory() {
    if (!sessionId) return;
    setMemoryOpen(true);
    setMemoryLoading(true);
    setMemoryError("");
    try {
      const data = await requestJson(sessionPath(sessionId, activeBranchId, "/memory"));
      setMemoryData(data);
    } catch (err) {
      setMemoryError(err.message || "读取失败，请稍后重试。");
    } finally {
      setMemoryLoading(false);
    }
  }

  const greeting = (() => {
    // 按北京时间（Asia/Shanghai）计算，不依赖浏览器所在时区。
    const hourText = new Intl.DateTimeFormat("en-US", {
      timeZone: "Asia/Shanghai",
      hour: "2-digit",
      hourCycle: "h23",
    }).format(new Date());
    const hour = Number(hourText) % 24;
    if (hour < 6) return "夜深了";
    if (hour < 12) return "上午好";
    if (hour < 18) return "下午好";
    return "晚上好";
  })();
  const displayName = user.display_name?.trim() || "朋友";

  function handleNewSession() {
    if (loading || restoring || uploading) return;
    setMode("health_qa");
    handleReset();
    requestAnimationFrame(() => {
      composerRef.current?.focus({ preventScroll: true });
    });
  }

  const locked = loading || restoring || uploading;
  const verify = !INVITE_ONLY && user.email_verified === false;
  const brand = (
    <button
      type="button"
      className="brand sidebar-brand"
      onClick={handleNewSession}
      disabled={locked}
      aria-label="Consult/Lab 首页"
    >
      <span className="brand-mark">
        <BrandLogo size={23} />
      </span>
      <span>
        Consult<span className="brand-light">/Lab</span>
      </span>
    </button>
  );
  const composer = (
    <Composer
      hero={!hasConversation}
      onJump={showJump ? jumpToEnd : null}
      mode={mode}
      onModeChange={handleModeChange}
      input={input}
      setInput={setInput}
      composerRef={composerRef}
      attachments={attachments}
      onFiles={handleFiles}
      onRemove={removeAttachment}
      onSend={handleSend}
      error={uploadError || error}
      loading={loading}
      restoring={restoring}
      uploading={uploading}
    />
  );

  return (
    <div className="workspace">
      <a className="skip-link" href="#main-content">
        跳到主要内容
      </a>
      <aside className="app-sidebar" aria-label="工作台导航">
        {brand}
        <button
          className="sidebar-new"
          type="button"
          onClick={handleNewSession}
          disabled={locked}
        >
          <Icon name="plus" size={20} /> 新建问诊
        </button>
        <nav className="sidebar-nav" aria-label="主要导航">
          {!narrow && (
            <HistoryDrawer
              inline
              open
              refreshToken={`${sessionId || ""}:${state?.turn_id || 0}:${messages.length}`}
              disabled={locked}
              currentSessionId={sessionId}
              onClose={() => {}}
              onOpen={openHistorySession}
              onDeleted={handleHistoryDeleted}
            />
          )}
        </nav>
        <div className="sidebar-bottom">
          {verify && (
            <button
              type="button"
              onClick={() => setVerifyOpen(true)}
              title="验证后可用于找回密码"
            >
              <Icon name="mail" />
              验证邮箱
            </button>
          )}
          <button type="button" onClick={() => setPrivacyOpen(true)}>
            <Icon name="shield" />
            隐私与数据
          </button>
          <div className="sidebar-user">
            <span className="sidebar-avatar" aria-hidden="true">
              {Array.from(displayName)[0].toUpperCase()}
            </span>
            <div className="sidebar-user-info">
              <strong>{displayName}</strong>
              {INVITE_ONLY ? (
                <span>临时工作区</span>
              ) : (
                <span title={user.email}>{user.email}</span>
              )}
            </div>
            <button
              className="sidebar-logout"
              type="button"
              onClick={handleLogout}
              disabled={locked}
              title="退出登录"
              aria-label="退出登录"
            >
              <Icon name="logout" />
            </button>
          </div>
        </div>
      </aside>

      <div className="app-main">
        <header className="mobile-topbar">
          {brand}
          <div className="mobile-actions">
            <button
              type="button"
              onClick={handleNewSession}
              disabled={locked}
              aria-label="新建问诊"
            >
              <Icon name="plus" size={21} />
            </button>
            <button
              type="button"
              onClick={() => setHistoryOpen(true)}
              disabled={locked}
              aria-label="历史会话"
            >
              <Icon name="history" />
            </button>
            <button
              type="button"
              aria-label="账户与隐私"
              aria-haspopup="dialog"
              onClick={() => accountDialog.current.showModal()}
            >
              <span className="sidebar-avatar">{Array.from(displayName)[0]}</span>
            </button>
          </div>
        </header>
        <dialog
          className="workspace-dialog account-dialog"
          ref={accountDialog}
          aria-label="账户与隐私"
        >
          <form method="dialog">
            <div className="dialog-heading">
              <strong>{displayName}</strong>
              <button className="history-close" aria-label="关闭账户菜单">
                ✕
              </button>
            </div>
            {verify && (
              <button onClick={() => setVerifyOpen(true)}>
                <Icon name="mail" />
                验证邮箱
              </button>
            )}
            <button onClick={() => setPrivacyOpen(true)}>
              <Icon name="shield" />
              隐私与数据
            </button>
            <button disabled={locked} onClick={handleLogout}>
              <Icon name="logout" />
              退出登录
            </button>
          </form>
        </dialog>
        <dialog
          className="workspace-dialog"
          ref={modeDialog}
          aria-labelledby="mode-title"
        >
          <form method="dialog">
            <h2 id="mode-title">切换到{MODE_LABELS[pendingMode]}？</h2>
            {messages.length > 0 && (
              <p>切换会开启新任务，当前对话可在历史会话中查看。</p>
            )}
            {attachments.length > 0 && <p>已选附件不会带入新任务。</p>}
            <div className="confirm-actions">
              <button className="confirm-cancel">取消</button>
              <button className="primary-action" onClick={() => applyMode(pendingMode)}>
                确认切换
              </button>
            </div>
          </form>
        </dialog>
        <main id="main-content" className="app-content" tabIndex={-1}>
          {!hasConversation ? (
            <div className="home-scroll">
              <section className="home-stage" aria-labelledby="home-title">
                <div className="home-copy">
                  <div>
                    <h1 id="home-title">
                      {greeting}，<span>{displayName}</span>
                    </h1>
                    <p>今天想了解什么健康问题？</p>
                  </div>
                  <img src={sprigUrl} alt="" />
                </div>
                {composer}
                <Examples
                  key={mode}
                  mode={mode}
                  onChoose={(question) => {
                    setInput((draft) =>
                      draft.trim() ? draft.trimEnd() + "\n" + question : question,
                    );
                    composerRef.current?.focus();
                  }}
                />
              </section>
              <p className="home-notice">
                <Icon name="shield" size={15} />
                {INVITE_ONLY
                  ? "仅限虚构病例，请勿提交真实信息或病历。服务休眠后数据将清空。"
                  : "仅限虚构病例演示，不提供真实医疗诊断、治疗或用药指导。"}
              </p>
            </div>
          ) : (
            <section
              className={
                "conversation-stage" +
                (!(mode === "deep_search" && drawerCitations)
                  ? " conversation-stage-single"
                  : "")
              }
              aria-label="问诊对话"
            >
              <div className="chat-column">
                <div className="conversation-header">
                  <h1>
                    <Icon name={mode} size={20} />
                    {MODE_LABELS[mode] || "问诊对话"}
                  </h1>
                  <span
                    className={"phase-pill" + (isRisk ? " phase-risk" : "")}
                    role="status"
                  >
                    {restoring ? "恢复中" : loading ? "回答中" : phase}
                  </span>
                  <div className="panel-actions">
                    {sessionId && (
                      <button
                        className={
                          "branch-pill" +
                          (activeBranchId !== "main" ? " branch-pill-active" : "")
                        }
                        type="button"
                        onClick={openBranchModal}
                        disabled={locked}
                        title="查看分支与事件历史"
                      >
                        <Icon name="branch" size={15} />
                        <span>{activeBranchObj?.title || "主干对话"}</span>
                        {branches.length > 1 && (
                          <span className="branch-count">{branches.length}</span>
                        )}
                      </button>
                    )}
                    {sessionId && (
                      <button
                        className="header-action"
                        type="button"
                        onClick={openMemory}
                        disabled={locked}
                        aria-label="会话记忆"
                        title="会话记忆"
                      >
                        <Icon name="book" />
                        <span>会话记忆</span>
                      </button>
                    )}
                    <button
                      className="header-action restart"
                      type="button"
                      onClick={handleNewSession}
                      disabled={locked}
                      aria-label="重新开始"
                      title="重新开始"
                    >
                      <Icon name="plus" />
                      <span>重新开始</span>
                    </button>
                  </div>
                </div>

                <ChatTranscript
                  messages={messages}
                  restoring={restoring}
                  streamRef={streamRef}
                  onScroll={onScroll}
                  onJump={jumpToQuestion}
                >
                  <div className="chat-turns">
                    {restoring ? (
                      <div className="empty-chat">正在恢复会话…</div>
                    ) : (
                      messages.map((item, index) => (
                        <div
                          className={
                            "message-row " +
                            (item.role === "user" ? "from-user" : "from-agent")
                          }
                          key={index}
                          data-question-index={item.role === "user" ? index : undefined}
                          tabIndex={item.role === "user" ? -1 : undefined}
                        >
                          <div className="message-content">
                            {item.role === "agent" &&
                              item.mode !== "deep_search" &&
                              thinkingHistory[index] && (
                                <ThinkingTimeline
                                  steps={thinkingHistory[index].steps}
                                  totalMs={thinkingHistory[index].totalMs}
                                  mode={item.mode || "health_qa"}
                                  isLive={false}
                                />
                              )}
                            {item.attachments?.length > 0 && (
                              <div className="message-files">
                                {item.attachments.map((file) =>
                                  file.kind === "image" && file.file_id ? (
                                    <a
                                      key={file.file_id || file.filename}
                                      className="message-image-link"
                                      href={`/files/${file.file_id}`}
                                      target="_blank"
                                      rel="noreferrer"
                                      title={file.filename || "点击查看大图"}
                                    >
                                      <img
                                        className="message-image-thumb"
                                        src={`/files/${file.file_id}`}
                                        alt={file.filename || "上传图片"}
                                        loading="lazy"
                                      />
                                    </a>
                                  ) : (
                                    <span
                                      className="message-document"
                                      key={file.file_id || file.filename}
                                    >
                                      <Icon name="report" />
                                      {file.filename || file.kind}
                                    </span>
                                  ),
                                )}
                              </div>
                            )}
                            <div
                              className={
                                "message-bubble" +
                                (isRisk &&
                                result.risk_message &&
                                item.role === "agent" &&
                                item.text.includes(result.risk_message)
                                  ? " risk-bubble"
                                  : "")
                              }
                            >
                              {item.role === "agent" && item.mode === "deep_search" ? (
                                <div className="ds-card">
                                  {(() => {
                                    const msgCitations =
                                      item.citations?.length > 0
                                        ? item.citations
                                        : index === messages.length - 1
                                          ? state?.task_result?.citations || []
                                          : [];
                                    const msgStats =
                                      item.search_stats ||
                                      (index === messages.length - 1
                                        ? state?.task_result?.search_stats
                                        : null);
                                    const retrieved =
                                      msgStats?.retrieved_count ?? msgCitations.length;
                                    const cited =
                                      msgStats?.cited_count ?? msgCitations.length;
                                    const openDrawer = (citeNum = null) => {
                                      if (!msgCitations.length) return;
                                      setDrawerCitations(msgCitations);
                                      setActiveCiteIndex(citeNum);
                                    };
                                    return (
                                      <>
                                        {msgCitations.length > 0 && (
                                          <button
                                            type="button"
                                            className="ds-summary-bar"
                                            onClick={() => openDrawer(null)}
                                          >
                                            <div className="ds-summary-main">
                                              <span className="ds-summary-icon">✦</span>
                                              <span>
                                                总计检索 <strong>{retrieved}</strong>{" "}
                                                篇专业资料，引用{" "}
                                                <strong>{cited}</strong> 篇
                                              </span>
                                              <span className="ds-summary-arrow">
                                                ›
                                              </span>
                                            </div>
                                            <div className="ds-summary-sub">
                                              深度搜索 · 基于权威文献与指南的综合分析
                                            </div>
                                          </button>
                                        )}
                                        {(thinkingHistory[index] || msgStats) && (
                                          <ThinkingTimeline
                                            steps={thinkingHistory[index]?.steps || []}
                                            totalMs={
                                              thinkingHistory[index]?.totalMs || 0
                                            }
                                            mode="deep_search"
                                            searchStats={msgStats}
                                            isLive={false}
                                          />
                                        )}
                                        <DeepSearchBody
                                          text={item.text}
                                          onCiteClick={(num) => openDrawer(num)}
                                        />
                                        <div className="respond-disclaimer">
                                          内容由 AI 生成仅供参考，不替代专业医师诊疗
                                        </div>
                                      </>
                                    );
                                  })()}
                                </div>
                              ) : item.role === "agent" &&
                                (item.mode === "report" || item.mode === "drug") ? (
                                <div className="respond-blocks">
                                  {item.blocks
                                    ?.filter(
                                      (block) =>
                                        block.type === "warning" &&
                                        block.title?.includes("危急值"),
                                    )
                                    .map((block, bIdx) => (
                                      <div
                                        key={`crit-${bIdx}`}
                                        className="respond-block respond-block-warning"
                                      >
                                        {block.title && (
                                          <div className="respond-block-title">
                                            <ReplyInline text={block.title} />
                                          </div>
                                        )}
                                        <div>
                                          <ReplyInline text={block.content} />
                                        </div>
                                      </div>
                                    ))}
                                  <DeepSearchBody text={item.text} />
                                  {item.blocks
                                    ?.filter(
                                      (block) =>
                                        block.type === "list" &&
                                        block.items?.length > 0,
                                    )
                                    .map((block, bIdx) => (
                                      <div
                                        key={`list-${bIdx}`}
                                        className="respond-block respond-block-list-card"
                                      >
                                        {block.title && (
                                          <div className="respond-block-title">
                                            <ReplyInline text={block.title} />
                                          </div>
                                        )}
                                        <ul className="respond-block-list">
                                          {block.items.map((sub, sIdx) => (
                                            <li key={sIdx}>
                                              <ReplyInline text={sub} />
                                            </li>
                                          ))}
                                        </ul>
                                      </div>
                                    ))}
                                  {item.question && (
                                    <div className="respond-question-card">
                                      <div className="respond-question-title">
                                        需要确认：
                                        <ReplyInline text={item.question.text} />
                                      </div>
                                      {item.question.why && (
                                        <div className="respond-question-why">
                                          <ReplyInline text={item.question.why} />
                                        </div>
                                      )}
                                    </div>
                                  )}
                                  <div className="respond-disclaimer">
                                    内容由 AI 生成仅供参考，持续不适请及时就医
                                  </div>
                                </div>
                              ) : item.role === "agent" && item.blocks?.length > 0 ? (
                                <div className="respond-blocks">
                                  {item.blocks
                                    .filter((block) => block.type !== "citation")
                                    .map((block, bIdx) => (
                                      <div
                                        key={bIdx}
                                        className={`respond-block respond-block-${block.type || "text"}`}
                                      >
                                        {block.title && (
                                          <div className="respond-block-title">
                                            <ReplyInline text={block.title} />
                                          </div>
                                        )}
                                        {block.items?.length > 0 ? (
                                          <ul className="respond-block-list">
                                            {block.items.map((sub, sIdx) => (
                                              <li key={sIdx}>
                                                <DeepSearchBody text={sub} />
                                              </li>
                                            ))}
                                          </ul>
                                        ) : (
                                          <div>
                                            {block.condition ? (
                                              <>
                                                <span className="respond-condition">
                                                  <ReplyInline text={block.condition} />
                                                  ：
                                                </span>
                                                <ReplyInline text={block.content} />
                                              </>
                                            ) : (
                                              <DeepSearchBody text={block.content} />
                                            )}
                                          </div>
                                        )}
                                      </div>
                                    ))}
                                  {item.question && (
                                    <div className="respond-question-card">
                                      <div className="respond-question-title">
                                        需要确认：
                                        <ReplyInline text={item.question.text} />
                                      </div>
                                      {item.question.why && (
                                        <div className="respond-question-why">
                                          <ReplyInline text={item.question.why} />
                                        </div>
                                      )}
                                    </div>
                                  )}
                                  <div className="respond-disclaimer">
                                    内容由 AI 生成仅供参考，持续不适请及时就医
                                  </div>
                                </div>
                              ) : item.role === "agent" ? (
                                <div className="respond-blocks">
                                  <DeepSearchBody text={item.text} />
                                  <div className="respond-disclaimer">
                                    内容由 AI 生成仅供参考，持续不适请及时就医
                                  </div>
                                </div>
                              ) : (
                                item.text
                              )}
                            </div>
                            {sessionId && messageEventIds[index] && (
                              <div className="message-branch-bar">
                                <button
                                  type="button"
                                  className="message-branch-btn"
                                  onClick={() => {
                                    const ev = messageEventIds[index];
                                    setPendingBranchEvent({
                                      event_id: ev.event_id,
                                      turn_id: ev.turn_id,
                                      preview: (item.text || "").slice(0, 24),
                                    });
                                    setBranchTitleInput(
                                      `从第 ${ev.turn_id || index + 1} 步分支`,
                                    );
                                  }}
                                  disabled={locked}
                                >
                                  <Icon name="branch" size={14} /> 从此处分支
                                </button>
                              </div>
                            )}
                          </div>
                        </div>
                      ))
                    )}

                    {!loading &&
                      (pendingQuestion || !hasResult) &&
                      suggestedReplies.length > 0 && (
                        <div className="reply-chips">
                          {suggestedReplies.map((reply) => (
                            <button
                              key={reply}
                              className="reply-chip"
                              onClick={() => handleSend(reply)}
                              disabled={locked}
                            >
                              {reply}
                            </button>
                          ))}
                        </div>
                      )}

                    {!loading &&
                      !pendingQuestion &&
                      mode === "health_qa" &&
                      followUpPrompts.length > 0 && (
                        <div className="reply-chips followup-prompt-chips">
                          {followUpPrompts.map((prompt) => (
                            <button
                              key={prompt}
                              className="reply-chip followup-prompt-chip"
                              onClick={() => handleSend(prompt)}
                              disabled={locked}
                            >
                              {prompt}
                            </button>
                          ))}
                        </div>
                      )}

                    {loading && (
                      <div className="message-row from-agent">
                        <div className="message-content">
                          <ThinkingTimeline
                            steps={thinkingSteps}
                            isLive={true}
                            mode={mode}
                            liveThinking={liveThinking}
                          />
                          {liveStore && <StreamingReply store={liveStore} />}
                        </div>
                      </div>
                    )}
                  </div>
                </ChatTranscript>
                <div className="composer-dock">{composer}</div>
              </div>

              {mode === "deep_search" && drawerCitations && (
                <CitationDrawer
                  citations={drawerCitations}
                  activeIndex={activeCiteIndex}
                  onClose={() => {
                    setDrawerCitations(null);
                    setActiveCiteIndex(null);
                  }}
                />
              )}
            </section>
          )}
        </main>
      </div>

      {memoryOpen && (
        <div
          className="memory-overlay"
          role="dialog"
          aria-modal="true"
          aria-label="会话记忆"
          onClick={() => setMemoryOpen(false)}
        >
          <div className="memory-panel" onClick={(event) => event.stopPropagation()}>
            <div className="memory-header">
              <div>
                <span className="section-kicker">SESSION MEMORY</span>
                <h2>会话记忆</h2>
              </div>
              <button
                className="history-close"
                onClick={() => setMemoryOpen(false)}
                aria-label="关闭记忆视图"
              >
                ✕
              </button>
            </div>
            <p className="memory-note">这里只展示当前会话中跨轮保留的补充信息。</p>
            {memoryLoading && <p className="muted">正在读取记忆…</p>}
            {memoryError && <p className="feedback-error">{memoryError}</p>}
            {!memoryLoading && !memoryError && memoryData && (
              <SessionMemory data={memoryData} />
            )}
          </div>
        </div>
      )}
      {branchModalOpen && (
        <div
          className="memory-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label="分支与事件历史"
          onClick={() => setBranchModalOpen(false)}
        >
          <div
            className="memory-panel branch-panel"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="memory-header">
              <div>
                <span className="section-kicker">SESSION BRANCHES</span>
                <h2>分支与事件树</h2>
              </div>
              <button
                className="history-close"
                onClick={() => setBranchModalOpen(false)}
                aria-label="关闭分支视图"
              >
                ✕
              </button>
            </div>
            {branchNotice && <div className="branch-notice">{branchNotice}</div>}
            {branchError && <p className="feedback-error">{branchError}</p>}
            {branchLoading ? (
              <p className="muted">正在加载分支与事件…</p>
            ) : (
              <div className="branch-modal-body">
                <div className="branch-list-section">
                  <div className="branch-section-title">
                    已有分支 ({branches.length || 1})
                  </div>
                  <div className="branch-chip-list">
                    {(branches.length
                      ? branches
                      : [
                          {
                            branch_id: "main",
                            title: "主干对话",
                            event_count: branchEvents.length,
                          },
                        ]
                    ).map((br) => (
                      <button
                        key={br.branch_id}
                        type="button"
                        className={
                          "branch-item-btn" +
                          (br.branch_id === activeBranchId ? " active" : "")
                        }
                        disabled={loading || restoring || creatingBranch}
                        onClick={() => handleSelectBranch(br.branch_id)}
                      >
                        <span className="branch-item-title">
                          {br.title || br.branch_id}
                        </span>
                        <span className="branch-item-meta">
                          {br.branch_id} · {br.event_count ?? 0} 事件
                        </span>
                      </button>
                    ))}
                  </div>
                </div>
                <div className="branch-events-section">
                  <div className="branch-section-title">
                    当前分支事件链 ({branchEvents.length})
                  </div>
                  {branchEvents.length === 0 ? (
                    <p className="muted">暂无事件记录。</p>
                  ) : (
                    <ul className="branch-event-list">
                      {branchEvents.map((ev) => (
                        <li key={ev.event_id} className="branch-event-item">
                          <div className="branch-event-main">
                            <span className="branch-event-type">
                              {EVENT_LABELS[ev.type] || ev.type}
                            </span>
                            <span className="branch-event-turn">
                              第 {ev.turn_id} 轮
                            </span>
                            <span className="branch-event-preview">
                              {ev.payload?.text ||
                                ev.payload?.tool_name ||
                                ev.payload?.status ||
                                ev.event_id}
                            </span>
                          </div>
                          <button
                            type="button"
                            className="message-branch-btn"
                            onClick={() =>
                              handleCreateBranch(
                                ev.event_id,
                                `从第 ${ev.turn_id} 轮的${EVENT_LABELS[ev.type] || ev.type}分支`,
                              )
                            }
                            disabled={creatingBranch}
                          >
                            从此步开分支
                          </button>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              </div>
            )}
          </div>
        </div>
      )}
      {pendingBranchEvent && (
        <div
          className="memory-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label="新建分支"
          onClick={() => setPendingBranchEvent(null)}
        >
          <div
            className="memory-panel branch-create-panel"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="memory-header">
              <div>
                <span className="section-kicker">NEW BRANCH</span>
                <h2>从此步开新分支</h2>
              </div>
              <button
                className="history-close"
                onClick={() => setPendingBranchEvent(null)}
                aria-label="取消"
              >
                ✕
              </button>
            </div>
            <p className="memory-note">
              将从第 {pendingBranchEvent.turn_id} 轮（
              {pendingBranchEvent.preview || "当前节点"}
              ）创建新分支，不继承该步骤之后的追问状态。
            </p>
            <input
              type="text"
              className="branch-title-input"
              value={branchTitleInput}
              onChange={(e) => setBranchTitleInput(e.target.value)}
              placeholder="输入分支名称（可选）"
              maxLength={80}
            />
            <div className="branch-create-actions">
              <button
                type="button"
                className="text-button"
                onClick={() => setPendingBranchEvent(null)}
                disabled={creatingBranch}
              >
                取消
              </button>
              <button
                type="button"
                className="branch-confirm-btn"
                onClick={() =>
                  handleCreateBranch(pendingBranchEvent.event_id, branchTitleInput)
                }
                disabled={creatingBranch}
              >
                {creatingBranch ? "创建中…" : "确认开新分支"}
              </button>
            </div>
          </div>
        </div>
      )}
      <HistoryDrawer
        open={historyOpen && narrow}
        currentSessionId={sessionId}
        onClose={() => setHistoryOpen(false)}
        onOpen={openHistorySession}
        onDeleted={handleHistoryDeleted}
      />
      <PrivacyPanel
        open={privacyOpen}
        user={user}
        onClose={() => setPrivacyOpen(false)}
        onConsented={setUser}
        onDeleted={() => {
          handleReset();
          if (INVITE_ONLY) {
            window.location.replace("/");
            return;
          }
          setSessionId(null);
          setState(null);
          setMessages([]);
          setUser(null);
        }}
      />
      <EmailVerifyPanel
        open={verifyOpen}
        user={user}
        onClose={() => setVerifyOpen(false)}
        onVerified={setUser}
      />
    </div>
  );
}
