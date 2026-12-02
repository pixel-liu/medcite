from functools import lru_cache

from langchain.agents import create_agent
from langchain_core.language_models import BaseChatModel

from app.config import get_settings
from app.runtime_settings import get_effective_settings
from app.models import create_model
from app.tools import TOOLS

SYSTEM_PROMPT = """你是一个简洁的中文助手。
遇到整数加法，必须调用 add_numbers 工具，并根据实际工具结果回答。
用户询问当前时间、今天日期或星期几时，必须调用 get_current_time 工具。
未指定时区时使用北京时间；查询 UTC 时间时传入 UTC。根据工具返回的时间回答。
其他问题正常回答。不知道时明确说明，不要编造工具执行结果。
"""


def build_agent(model: BaseChatModel):
    # 框架负责“调用模型 -> 执行工具 -> 再调用模型”的循环。
    # 这里先保持无状态，不接数据库或会话记忆。
    return create_agent(model=model, tools=TOOLS, system_prompt=SYSTEM_PROMPT)


def get_agent():
    settings = get_effective_settings()
    return _configured_agent(settings.deepseek_model,settings.model_timeout_seconds,settings.deepseek_api_key)


@lru_cache(maxsize=8)
def _configured_agent(model_name, timeout, api_key):
    # 首次聊天时才创建模型；没填密钥也能启动并访问 /health、/docs。
    return build_agent(create_model(get_settings().model_copy(update={"deepseek_model":model_name,"model_timeout_seconds":timeout,"deepseek_api_key":api_key})))
