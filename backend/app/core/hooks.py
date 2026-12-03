"""HookBus：分阶段、按优先级、可 fail-close / fail-open 的钩子总线。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from backend.app.core.contracts import TurnContext

HookStage = Literal["pre_input", "pre_model", "pre_tool", "post_tool", "post_output"]
FailurePolicy = Literal["fail_close", "fail_open"]
HookAction = Literal["pass", "block", "replace"]


@dataclass(frozen=True)
class HookResult:
    """单个 hook 的返回结果。"""

    action: HookAction = "pass"
    payload: Any = None
    reason: str = ""
    rule: str = ""
    trace: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class HookEvent:
    """传递给 hook handler 的事件对象。"""

    stage: HookStage
    context: TurnContext
    payload: Any = None


@dataclass(frozen=True)
class Hook:
    """一个可注册到 HookBus 的钩子定义。"""

    name: str
    stage: HookStage
    handler: Callable[[HookEvent], HookResult]
    priority: int = 100
    failure_policy: FailurePolicy = "fail_close"
    enabled: Callable[[TurnContext], bool] | None = None


@dataclass
class HookBusOutcome:
    """HookBus 执行完某一阶段后的聚合结果。"""

    blocked: bool = False
    payload: Any = None
    reason: str = ""
    rule: str = ""
    blocked_by: str = ""
    traces: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)


class HookBus:
    """按 stage 分组、按 priority 升序（同优先级按注册顺序）执行 hooks。"""

    def __init__(self, hooks: list[Hook] | tuple[Hook, ...] = ()) -> None:
        self._hooks: list[tuple[int, Hook]] = []
        for hook in hooks:
            self.register(hook)

    def register(self, hook: Hook) -> None:
        self._hooks.append((len(self._hooks), hook))

    def hooks_for(self, stage: HookStage) -> list[Hook]:
        matched = [
            (order, hook) for order, hook in self._hooks if hook.stage == stage
        ]
        matched.sort(key=lambda item: (item[1].priority, item[0]))
        return [hook for _, hook in matched]

    def run(self, stage: HookStage, context: TurnContext, payload: Any = None) -> HookBusOutcome:
        current_payload = payload
        traces: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []

        for hook in self.hooks_for(stage):
            if hook.enabled is not None:
                try:
                    if not hook.enabled(context):
                        traces.append({"hook": hook.name, "stage": stage, "action": "skip"})
                        continue
                except Exception as exc:
                    err = {"hook": hook.name, "stage": stage, "error": f"{type(exc).__name__}: {exc}"}
                    errors.append(err)
                    if hook.failure_policy == "fail_close":
                        traces.append({**err, "action": "block", "failure_policy": "fail_close"})
                        return HookBusOutcome(
                            blocked=True,
                            payload=current_payload,
                            reason=err["error"],
                            rule="HOOK_ERROR",
                            blocked_by=hook.name,
                            traces=traces,
                            errors=errors,
                        )
                    traces.append({**err, "action": "pass", "failure_policy": "fail_open"})
                    continue

            try:
                result = hook.handler(HookEvent(stage=stage, context=context, payload=current_payload))
            except Exception as exc:
                err = {"hook": hook.name, "stage": stage, "error": f"{type(exc).__name__}: {exc}"}
                errors.append(err)
                if hook.failure_policy == "fail_close":
                    traces.append({**err, "action": "block", "failure_policy": "fail_close"})
                    return HookBusOutcome(
                        blocked=True,
                        payload=current_payload,
                        reason=err["error"],
                        rule="HOOK_ERROR",
                        blocked_by=hook.name,
                        traces=traces,
                        errors=errors,
                    )
                traces.append({**err, "action": "pass", "failure_policy": "fail_open"})
                continue

            trace_entry = {
                "hook": hook.name,
                "stage": stage,
                "action": result.action,
                "rule": result.rule,
                **result.trace,
            }
            traces.append(trace_entry)

            if result.action == "block":
                next_payload = result.payload if result.payload is not None else current_payload
                return HookBusOutcome(
                    blocked=True,
                    payload=next_payload,
                    reason=result.reason,
                    rule=result.rule,
                    blocked_by=hook.name,
                    traces=traces,
                    errors=errors,
                )

            if result.action == "replace" and result.payload is not None:
                current_payload = result.payload

        return HookBusOutcome(
            blocked=False,
            payload=current_payload,
            traces=traces,
            errors=errors,
        )
