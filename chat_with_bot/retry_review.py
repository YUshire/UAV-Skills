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


class RetryReview(AgentHook):
    def __init__(self):
        super().__init__(reraise=True)
        self.invalid = 0
        self.drafts = Counter()
        self.writes = 0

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
            obj = object_from(result)
            if obj.get("status") in ("INVALID_ARGUMENT", "MISSING_PARAMETER"):
                self.invalid += 1
            elif obj.get("status"):
                self.invalid = 0
            if obj.get("validated") is True and isinstance(obj.get("summary"), dict):
                summary = obj["summary"]
                people = frozenset(a["uav_id"] for s in [summary, *(summary.get("scenarios") or [])]
                                   for a in (s.get("participants") or s.get("assignments") or [])
                                   if isinstance(a, dict) and isinstance(a.get("uav_id"), str))
                if people:
                    self.drafts[people] += 1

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
