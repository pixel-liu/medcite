from langchain_deepseek import ChatDeepSeek

from app.config import Settings


class ModelNotConfiguredError(RuntimeError):
    """服务可以启动，但调用模型前必须配置密钥。"""


def create_model(settings: Settings, *, max_retries: int = 1) -> ChatDeepSeek:
    key = settings.deepseek_api_key.get_secret_value().strip()
    if not key:
        raise ModelNotConfiguredError("请由管理员在系统设置中配置模型 API Key。")

    # 后续更换模型供应商，主要修改这个工厂函数。
    return ChatDeepSeek(
        model=settings.deepseek_model,
        api_key=key,
        temperature=0,
        timeout=settings.model_timeout_seconds,
        max_retries=max_retries,
    )
