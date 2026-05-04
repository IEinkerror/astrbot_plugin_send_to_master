from astrbot.api.event import filter, AstrMessageEvent, MessageChain
from astrbot.api.star import Context, Star, register
from astrbot.api import logger, AstrBotConfig
from astrbot.api.platform import MessageType
import astrbot.api.message_components as Comp
import asyncio
import copy

PLATFORM_ID = "default"
MAX_MSG = 99


def mask_qq(qq: str) -> str:
    """脱敏QQ号，只显示前两位和后两位"""
    qq = qq.strip()
    if len(qq) <= 4:
        return qq
    return qq[:2] + "*" * (len(qq) - 4) + qq[-2:]


def has_content(components: list) -> bool:
    """判断消息组件是否有实际内容（非空文字、图片、表情等）"""
    for comp in components:
        if isinstance(comp, Comp.Plain) and comp.text.strip():
            return True
        if not isinstance(comp, Comp.Plain):
            return True  # 图片、表情等非纯文本组件
    return False


# 管理等待状态 {session_key: True/False}
waiting_flag: dict[str, bool] = {}
# 存储用户输入的多条消息组件 {session_key: [[comp1, comp2], ...]}
waiting_messages: dict[str, list[list]] = {}
# 存储发送者信息 {session_key: (user_name, user_id)}
waiting_sender: dict[str, tuple[str, str]] = {}


@register(
    "send_to_master",
    "AstrBot",
    "发送消息给主人。使用 /send_master 命令可以向主人发送消息。",
    "1.0.0",
)
class SendToMasterPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig = None) -> None:
        super().__init__(context)
        self.config = config or {}
        self.master_qq = str(self.config.get("master_qq", ""))
        self.master_name = str(self.config.get("master_name", ""))

    async def _forward_to_master(self, session_key: str):
        """将暂存的消息以聊天记录形式转发给主人"""
        msgs = waiting_messages.pop(session_key, [])
        sender_info = waiting_sender.get(session_key, ("未知", "未知"))
        user_name, user_id = sender_info

        if not msgs:
            return

        node_list = [
            Comp.Node(
                uin="0",
                name="系统",
                content=[Comp.Plain(f"收到来自 {user_name}（{user_id}）的信息")]
            )
        ]
        for comp_list in msgs:
            node_list.append(
                Comp.Node(
                    uin=user_id,
                    name=user_name,
                    content=comp_list
                )
            )

        nodes = Comp.Nodes(nodes=node_list)

        try:
            # 使用标准 session 字符串格式发送
            session_str = f"{PLATFORM_ID}:{MessageType.FRIEND_MESSAGE.value}:{self.master_qq}"
            chain = MessageChain()
            chain.chain.append(nodes)
            await self.context.send_message(session_str, chain)

            logger.info(
                f"已将 {len(msgs)} 条消息转发给主人 {self.master_qq}，来自 {user_name}({user_id})"
            )
        except Exception as e:
            logger.error(f"发送消息给主人失败: {e}")
            raise

    @filter.command("send_master")
    async def send_master(self, event: AstrMessageEvent):
        """发送消息给主人"""
        user_name = event.get_sender_name()
        user_id = event.get_sender_id()
        session_key = event.unified_msg_origin

        # 群内禁用
        if event.get_group_id():
            yield event.plain_result("请以私聊形式发送")
            return

        # 如果已经在等待状态，提示
        if waiting_flag.get(session_key):
            yield event.plain_result("你已经在输入状态了，请继续发送内容，或发送*over结束，*nosend取消")
            return

        # 检查是否已配置主人QQ
        if not self.master_qq:
            yield event.plain_result("请先在插件配置中设置接收消息的主人QQ号（master_qq）")
            return

        # 初始化状态
        waiting_flag[session_key] = True
        waiting_messages[session_key] = []
        waiting_sender[session_key] = (user_name, user_id)

        master_display = f"{self.master_name}（{mask_qq(self.master_qq)}）" if self.master_name else mask_qq(self.master_qq)
        yield event.plain_result(
            f"开始输入，发送*over结束并以聊天记录形式转发给{master_display}，发送*nosend取消"
        )

        # 启动超时检测
        asyncio.create_task(self._timeout_check(session_key, 300))

    async def _timeout_check(self, session_key: str, timeout: int):
        """超时后自动清理"""
        try:
            await asyncio.sleep(timeout)
            if waiting_flag.get(session_key):
                waiting_flag.pop(session_key, None)
                waiting_messages.pop(session_key, None)
                waiting_sender.pop(session_key, None)
                logger.info(f"send_master 等待超时，session {session_key} 已清理")
        except asyncio.CancelledError:
            pass

    @filter.event_message_type(filter.EventMessageType.ALL, priority=9999)
    async def on_message(self, event: AstrMessageEvent):
        """监听所有消息，拦截处于等待状态的用户的消息"""
        session_key = event.unified_msg_origin

        if not waiting_flag.get(session_key):
            return

        msg = event.message_str.strip()
        cmd = msg.split()[-1] if msg.split() else ""

        # 获取消息的原始组件列表
        raw_components = event.message_obj.message if hasattr(event.message_obj, 'message') else []

        logger.info(
            f"send_master: 收到消息 msg='{msg}' cmd='{cmd}', "
            f"组件数={len(raw_components)}, 当前消息数={len(waiting_messages.get(session_key, []))}"
        )

        # 取消
        if cmd == "*nosend":
            waiting_flag.pop(session_key, None)
            waiting_messages.pop(session_key, None)
            waiting_sender.pop(session_key, None)
            event.stop_event()
            await event.send(event.make_result().message("已停止发送"))
            return

        # 结束并转发
        if cmd == "*over":
            waiting_flag.pop(session_key, None)
            event.stop_event()
            try:
                msgs = waiting_messages.get(session_key, [])
                if msgs:
                    await self._forward_to_master(session_key)
                    await event.send(
                        event.make_result().message(f"已将 {len(msgs)} 条消息以聊天记录形式发送给主人！")
                    )
                else:
                    await event.send(event.make_result().message("没有要发送的内容，已取消。"))
            except Exception as e:
                await event.send(event.make_result().message(f"发送失败: {str(e)}"))
            finally:
                waiting_messages.pop(session_key, None)
                waiting_sender.pop(session_key, None)
            return

        # 检查消息是否有实际内容
        if not has_content(raw_components):
            # 空内容直接忽略，不提示
            event.stop_event()
            return

        # 检查上限
        current_count = len(waiting_messages.get(session_key, []))
        if current_count >= MAX_MSG:
            # 已达上限，自动结束并转发
            waiting_flag.pop(session_key, None)
            event.stop_event()
            try:
                await self._forward_to_master(session_key)
                await event.send(
                    event.make_result().message(f"已达上限{MAX_MSG}条，已自动发送给主人！")
                )
            except Exception as e:
                await event.send(event.make_result().message(f"发送失败: {str(e)}"))
            finally:
                waiting_messages.pop(session_key, None)
                waiting_sender.pop(session_key, None)
            return

        # 暂存消息组件（深拷贝防止后续修改）
        waiting_messages[session_key].append(copy.deepcopy(raw_components))
        count = len(waiting_messages[session_key])
        await event.send(
            event.make_result().message(f"已接收 ({count}/{MAX_MSG}条)，继续输入或发送*over结束")
        )
        event.stop_event()

    @filter.event_message_type(filter.EventMessageType.ALL, priority=0)
    async def on_message_low(self, event: AstrMessageEvent):
        """低优先级占位"""
        pass

    async def terminate(self):
        waiting_flag.clear()
        waiting_messages.clear()
        waiting_sender.clear()
