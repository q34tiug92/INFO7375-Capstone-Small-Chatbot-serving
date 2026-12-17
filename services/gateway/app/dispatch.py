"""Own a slot until generation stops, including disconnects before the first chunk."""
import asyncio
import json
import logging

from redis.exceptions import RedisError
from starlette.responses import JSONResponse, Response

from .admission import LeaseLost
from .traffic import Lease

logger = logging.getLogger("gateway")


async def _disconnect(receive):
    while (await receive())["type"] != "http.disconnect":
        pass


async def _send_sse(send, event, more):
    data = "data: " + json.dumps(event) + "\n\n"
    await send({"type": "http.response.body", "body": data.encode(), "more_body": more})


class ChatResponse(Response):
    """One ASGI lifecycle for both JSON and SSE.

    The producer returns (HTTP status, response payload). No success event is
    sent until the producer has committed the turn and cleanup has run.
    """

    def __init__(self, lease: Lease, stream: bool, produce, finish):
        super().__init__(headers={"Cache-Control": "no-store"})
        self.lease, self.stream = lease, stream
        self.produce, self.finish = produce, finish

    async def __call__(self, scope, receive, send):
        lease = self.lease
        # Admission errors must still be ordinary HTTP errors even for SSE.
        await lease.admission.try_acquire(lease.owner, lease.request_id, lease.usage.prompt)

        async def delta(text):
            await _send_sse(send, {"type": "delta", "text": text}, True)

        async def run():
            if self.stream:
                await send({"type": "http.response.start", "status": 200,
                            "headers": [(b"content-type", b"text/event-stream; charset=utf-8"),
                                        (b"cache-control", b"no-store")]})
            return await self.produce(delta if self.stream else None)

        worker = asyncio.create_task(run())
        renew = asyncio.create_task(lease.maintain())
        disconnect = asyncio.create_task(_disconnect(receive))
        tasks = (worker, renew, disconnect)
        status = 499
        try:
            completed, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if disconnect in completed:
                return
            if worker in completed:
                status, payload = worker.result()
            else:
                try:
                    renew.result()
                except (LeaseLost, RedisError):
                    status, payload = 503, {"error": "admission_unavailable"}
        except OSError:
            # ASGI servers may raise on send instead of emitting http.disconnect.
            return
        finally:
            async def cleanup():
                for task in tasks:
                    task.cancel()
                # Close the upstream HTTP stream before giving the slot back.
                await asyncio.gather(*tasks, return_exceptions=True)
                try:
                    await lease.settle()
                except RedisError:
                    logger.warning("Redis settlement uncertain for request %s", lease.request_id)
            await asyncio.shield(cleanup())
            stats = self.finish(status)

        if self.stream:
            event = ({"type": "error", "status": status, **payload}
                     if "error" in payload else {"type": "done", **stats})
            await _send_sse(send, event, False)
        else:
            if status == 200:
                if payload.get("blocked"):
                    # A refused turn was not committed. Never advertise a new session for it.
                    stats.pop("conversation_id", None)
                payload.update(stats)
            await JSONResponse(payload, status_code=status, headers={"Cache-Control": "no-store"})(
                scope, receive, send
            )
