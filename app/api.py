import logging
from time import perf_counter

from fastapi import APIRouter, HTTPException
from langgraph.errors import GraphRecursionError
from openai import APIError

from app.agent import get_agent
from app.runtime_settings import get_effective_settings as get_settings
from app.models import ModelNotConfiguredError
from app.observability import METRICS
from app.schemas import ChatRequest, ChatResponse
from app.security import API_AUTH

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/health", tags=["基础"])
def health() -> dict[str, str]:
    # 进程存活检查，不访问模型，也不代表模型密钥有效。
    return {"status": "ok"}


@router.post("/api/chat", response_model=ChatResponse, tags=["Agent"], dependencies=API_AUTH)
async def chat(request: ChatRequest) -> ChatResponse:
    started = perf_counter()
    try:
        agent = get_agent()
        result = await agent.ainvoke(
            {"messages": [{"role": "user", "content": request.message}]},
            config={"recursion_limit": get_settings().agent_recursion_limit},
        )
    except ModelNotConfiguredError as exc:
        METRICS.observe_model(perf_counter() - started, "not_configured")
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except GraphRecursionError as exc:
        METRICS.observe_model(perf_counter() - started, "recursion_limit")
        raise HTTPException(status_code=502, detail="Agent 达到执行步数上限，请简化问题。") from exc
    except APIError as exc:
        METRICS.observe_model(perf_counter() - started, "error")
        # 不把供应商的原始错误或密钥返回给调用方。
        logger.warning("Model request failed: %s", type(exc).__name__)
        raise HTTPException(
            status_code=502, detail="模型调用失败，请检查密钥、网络和模型名称。"
        ) from exc

    METRICS.observe_model(perf_counter() - started)

    messages = result["messages"]
    content = messages[-1].content
    answer = content if isinstance(content, str) else "".join(
        block.get("text", "") for block in content if isinstance(block, dict)
    )
    return ChatResponse(
        answer=answer,
        tools_used=[message.name for message in messages if message.type == "tool" and message.name],
    )
