"""Demo traffic for screenshots and side-by-side checks (never real data): a pydantic-ai support agent driven by a
scripted model (no API key) or a small FastAPI shop. Needs pydantic-ai-slim, fastapi and httpx.

    python bench/demo_traffic.py agent 14 http://127.0.0.1:4397
    python bench/demo_traffic.py shop 40 http://127.0.0.1:4397
"""
import asyncio
import random
import sys

import openlogfire

role, count = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 12
ENDPOINT = sys.argv[3] if len(sys.argv) > 3 else "http://127.0.0.1:4318"

if role == "agent":
    openlogfire.configure(endpoint=ENDPOINT, service_name="support-agent", local_viewer=False, quiet=True)
    openlogfire.instrument_pydantic_ai()
    from pydantic_ai import Agent, ModelRetry
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
    from pydantic_ai.models.function import FunctionModel

    ORDERS = {"A-1001": ("shipped", 49.0), "A-1002": ("processing", 120.0), "A-1003": ("delivered", 15.5)}

    def model(messages, info):
        last = messages[-1].parts[-1]
        if isinstance(last, ToolReturnPart):
            return ModelResponse(parts=[TextPart(f"Here is what I found: {last.content}. Anything else I can help with?")])
        q = str(last.content)
        order = next((o for o in ORDERS if o in q), "A-1999")
        if "refund" in q:
            return ModelResponse(parts=[ToolCallPart("refund_order", {"order_id": order, "reason": "customer request"})])
        return ModelResponse(parts=[ToolCallPart("lookup_order", {"order_id": order})])

    agent = Agent(FunctionModel(model, model_name="gpt-4o-mini"), name="support",
                  instructions="You are a friendly support agent for an online shop. Use the tools to answer.")

    @agent.tool_plain
    def lookup_order(order_id: str) -> str:
        """Find an order's status."""
        if order_id not in ORDERS:
            raise ModelRetry(f"order {order_id} not found")
        status, total = ORDERS[order_id]
        return f"order {order_id} is {status} (total ${total:.2f})"

    @agent.tool_plain
    def refund_order(order_id: str, reason: str) -> str:
        """Refund an order."""
        if order_id not in ORDERS:
            raise ValueError(f"cannot refund unknown order {order_id}")
        return f"refund of ${ORDERS[order_id][1]:.2f} started for {order_id}"

    QUESTIONS = ["Where is my order A-1001?", "Can I get a refund for A-1003?", "What's the status of A-1002?",
                 "Has A-1003 arrived?", "Please refund order A-1002", "Where is order A-1999?"]

    async def main():
        for i in range(count):
            with openlogfire.session(f"chat-{i % 4}"):
                try:
                    await agent.run(QUESTIONS[i % len(QUESTIONS)])
                except Exception:
                    pass
            await asyncio.sleep(random.uniform(0.1, 0.4))
    asyncio.run(main())
else:
    openlogfire.configure(endpoint=ENDPOINT, service_name="shop-api", local_viewer=False, quiet=True)
    import httpx
    from fastapi import FastAPI, HTTPException
    app = FastAPI()
    openlogfire.instrument_fastapi(app)

    @app.get("/products/{pid}")
    async def product(pid: int):
        await asyncio.sleep(random.uniform(0.005, 0.06))
        if pid > 90:
            raise HTTPException(404, "no such product")
        return {"id": pid, "name": f"product {pid}"}

    @app.post("/checkout")
    async def checkout():
        await asyncio.sleep(random.uniform(0.05, 0.3))
        if random.random() < 0.15:
            raise RuntimeError("payment provider timed out")
        return {"ok": True}

    async def main():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://shop") as c:
            for i in range(count):
                await (c.post("/checkout") if i % 3 == 0 else c.get(f"/products/{random.randint(1, 100)}"))
                await asyncio.sleep(random.uniform(0.02, 0.15))
    asyncio.run(main())

from opentelemetry import trace  # noqa: E402
trace.get_tracer_provider().force_flush()
