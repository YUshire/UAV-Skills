"""Per-turn protection against repeated attempts in the planning-only chat harness."""
from collections import Counter
import re

from nanobot.agent.hook import AgentHook
if __package__:
    from .delivery_review import PLAN, object_from
else:
    from delivery_review import PLAN, object_from


class ReviewRequired(Exception):
    def __init__(self, reason, messages):
        super().__init__(reason)
        self.messages = messages


def _append_tool_notice(messages, text):
    """Attach a stop/wrap-up notice to the latest tool result without adding synthetic user/assistant turns."""
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "tool":
            cur = msg.get("content")
            msg["content"] = (cur if isinstance(cur, str) else str(cur or "")) + text
            return True
    return False


class RetryReview(AgentHook):
    def __init__(self):
        super().__init__(reraise=True)
        self.invalid = 0
        self.drafts = Counter()
        self.writes = 0
        self._warned = set()

    async def after_iteration(self, context):
        for call, result in zip(context.tool_calls, context.tool_results):
            args = call.arguments
            if call.name == "write_file" and "artifacts/requests/" in str(args.get("path")):
                if str(result).startswith("Successfully wrote"):
                    self.writes += 1
                continue
            if call.name != "exec" or not PLAN.search(str(args.get("command"))):
                continue
            self.writes = 0
            self._warned.discard("writes")
            obj = object_from(result)
            if obj.get("status") in ("INVALID_ARGUMENT", "MISSING_PARAMETER"):
                self.invalid += 1
            elif obj.get("status"):
                self.invalid = 0
                self._warned.discard("invalid")
            if obj.get("validated") is True and isinstance(obj.get("summary"), dict):
                summary = obj["summary"]
                people = frozenset(a["uav_id"] for s in [summary, *(summary.get("scenarios") or [])]
                                   for a in (s.get("participants") or s.get("assignments") or [])
                                   if isinstance(a, dict) and isinstance(a.get("uav_id"), str))
                if people:
                    self.drafts[people] += 1

        if self.invalid >= 3 and "invalid" not in self._warned:
            if _append_tool_notice(
                context.messages,
                "\n[系统提示] 已连续三次参数检查失败，继续修改或重跑将被中止；请立即停止试跑，直接基于已有结果向用户如实说明未核实项或需确认的参数。",
            ):
                self._warned.add("invalid")
        if any(count >= 3 for count in self.drafts.values()) and "drafts" not in self._warned:
            if _append_tool_notice(
                context.messages,
                "\n[系统提示] 同一组已反复生成三份草稿，继续修改或重跑将被中止；请立即停止试跑，直接向用户如实说明当前约束核验情况。",
            ):
                self._warned.add("drafts")
        if self.writes >= 5 and "writes" not in self._warned:
            if _append_tool_notice(
                context.messages,
                "\n[系统提示] 已连续写入多份请求文件且尚未调用规划工具，请立即调用 plan_mission.py 校验或直接回复用户，勿再继续重写请求文件。",
            ):
                self._warned.add("writes")

    async def before_execute_tools(self, context):
        # Let the model answer and read a final draft. Only stop another round of changes.
        for call in context.tool_calls:
            write = call.name in ("write_file", "edit_file") and "artifacts/requests/" in str(call.arguments.get("path"))
            plan = call.name == "exec" and PLAN.search(str(call.arguments.get("command")))
            if not (write or plan):
                continue
            reason = None
            if self.invalid >= 3:
                reason = "连续三次参数检查失败"
            elif any(count >= 3 for count in self.drafts.values()):
                reason = "同一组已反复生成三份草稿，不能据此认定约束已满足"
            elif self.writes >= 5 and call.name == "write_file":
                reason = "连续写入五份请求，期间没有新的规划反馈"
            if reason:
                # The runner has appended the proposed (unexecuted) call already.
                raise ReviewRequired(reason, context.messages[:-1])


async def run_chat(bot, question, session_key):
    options = {}
    if re.search(r"无人机|UAV|飞行|飞抵|飞至|巡逻|搜索|悬停", question, re.I):
        options["hooks"] = [RetryReview()]
    try:
        result = await bot.run(question, session_key=session_key, **options)
        return result.content, None
    except ReviewRequired as exc:
        return "", exc
