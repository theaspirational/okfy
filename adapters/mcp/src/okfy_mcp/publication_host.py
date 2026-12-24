"""The private stdio side of `okfy.plan` and `okfy.publication`, for the one client that keeps the intents.

Only `OKFY_PUBLICATION_SCRATCH` turns this on (`__main__`). What `publish` asks its Host goes to that
client as a JSON-RPC request on the connection the tool call came in on, and the publication goes on
only after the exact answer. Request ids, matching the answer and end of input are the SDK's
(`ServerSession.send_request`). What is ours, and why the SDK does not already do it:

* the worker thread: FastMCP runs a sync tool on the event loop, where a call that waits for the
  client's answer, or for the review lock, would stop the loop that has to read that answer;
* one time limit over sending AND waiting: the SDK's own covers only the waiting, so a client that
  stopped reading would hold the review lock for good;
* the check for a cancelled call when the worker thread is done: the SDK has answered that call, and
  a second answer is an AssertionError that ends the connection;
* the exact check of the answers;
* the one open plan of this connection.
"""
import contextlib
import inspect
import threading
from pathlib import Path
from typing import Annotated, Any

import anyio
import anyio.from_thread
import anyio.lowlevel
import anyio.to_thread
from mcp.types import Request
from pydantic import Field, RootModel

from okfy import plan as planning, publication
from okfy.evolution import refuse

SCRATCH_ENV = "OKFY_PUBLICATION_SCRATCH"
METHOD, READY, RECORD = "host/command", "okfy/publication-ready", "okfy/publication-record"
RECORD_SECONDS = 30


class StdioHost:
    """An `okfy.publication.Host` for one publish call. Its methods run in the worker thread."""

    def __init__(self, session):
        self._session = session

    def ready(self, announcement: dict) -> str:
        answer = anyio.from_thread.run(self._ask, {"command": READY, "ready": announcement})
        if set(answer) != {"attempt"} or not isinstance(answer["attempt"], str) \
                or not publication.UUID_RE.fullmatch(answer["attempt"]):
            raise RuntimeError("the host did not name the attempt it opened")
        return answer["attempt"]

    def record(self, intent: dict) -> None:
        answer = anyio.from_thread.run(self._ask, {"command": RECORD, "intent": intent})
        # `is True`: 1 == True, and only the literal is the contract.
        if set(answer) != {"stored"} or answer["stored"] is not True:
            raise RuntimeError("the host did not confirm that it stored the intent")

    async def _ask(self, params: dict) -> dict:
        request = Request[dict[str, Any], str](method=METHOD, params=params)
        with anyio.fail_after(RECORD_SECONDS):
            answer = (await self._session.send_request(request, RootModel[Any])).root
        if not isinstance(answer, dict):
            raise RuntimeError("the host's answer is not an object")
        return answer


class Plans:
    """The open plan of one connection. A call that finds another one at work on it is refused, not
    queued: a publication may be waiting for this very client."""

    def __init__(self, bundle, scratch: Path):
        self.bundle, self.scratch = bundle, scratch
        self._plan, self._busy = None, threading.Lock()

    @contextlib.contextmanager
    def _one_call(self):
        if not self._busy.acquire(blocking=False):
            refuse("another call is at work on this connection's plan")
        try:
            yield
        finally:
            self._busy.release()

    @contextlib.contextmanager
    def open(self, plan_id):
        with self._one_call():
            if plan_id is None or self._plan is None or self._plan.id != plan_id:
                refuse("plan_id does not name the open plan of this connection; nothing was written")
            yield self._plan

    def begin(self, plan_id, actor, write_origin):
        with self._one_call():
            if self._plan is not None:
                refuse("a plan is open on this connection; publish or discard it first")
            self._plan, answer = planning.Plan.begin(self.bundle, self.scratch, plan_id, actor=actor,
                                                     write_origin=write_origin)
            return answer

    def publish(self, plan_id, steps, host):
        with self.open(plan_id) as plan:
            try:
                return plan.publish(steps, host)
            finally:
                self._plan = None

    def discard(self, plan_id):
        with self.open(plan_id) as plan:
            plan.close()
            self._plan = None
            return {"effect": "discarded", "plan_id": plan_id}

    def close(self):
        """At the end of the connection, once no call is at work any more."""
        with self._busy:
            if self._plan is not None:
                self._plan.close()
                self._plan = None


def check_scratch(value: str, bundle_root: Path | None) -> Path:
    """Refuse at start: falling back to the unpublished write is what the caller opted out of."""
    path = Path(value)
    if not value or not path.is_absolute() or not path.is_dir():
        raise ValueError(f"{SCRATCH_ENV} must name an existing directory by absolute path")
    path = path.resolve()
    if bundle_root is not None and path.is_relative_to(bundle_root.resolve()):
        raise ValueError(f"{SCRATCH_ENV} must be outside the served bundle")
    try:
        return planning.check_scratch(path)
    except ValueError as exc:
        raise ValueError(f"{SCRATCH_ENV}: {exc}") from None


async def _in_worker(call):
    try:
        return await anyio.to_thread.run_sync(call)
    finally:                            # also when `call` raised: that would be an answer too
        await anyio.lowlevel.checkpoint_if_cancelled()


def off_loop(mcp, tool, run=None):
    """Register `tool` (its name, text and parameters) as an async twin that runs in a worker thread.
    With `run`, that is called instead and takes one more argument: `plan_id`."""
    signature = inspect.signature(tool, eval_str=True)

    async def twin(**arguments):
        return await _in_worker(lambda: (run or tool)(**arguments))

    if run is not None:
        plan_id = inspect.Parameter(
            "plan_id", inspect.Parameter.KEYWORD_ONLY, default=None,
            annotation=Annotated[str | None, Field(
                description="Set by the host: its open plan. A change is only staged there, never "
                            "live and never filed; without it, a change is refused and a read "
                            "is of the live bundle.")])
        signature = signature.replace(parameters=[*signature.parameters.values(), plan_id])
    twin.__name__, twin.__doc__, twin.__signature__ = tool.__name__, tool.__doc__, signature
    mcp.tool()(twin)
    return tool


def publish_tool(mcp, plans: Plans, result):
    async def okfy_plan_publish(plan_id: str, steps: list[str]) -> dict:
        """For the host, not for a model. Publish the open plan as one commit, or nothing. `steps`:
        the operation_id of every step in order. Asks the host for an attempt and to store the intent
        on this connection. The plan is closed afterwards. Returns what `okfy.publication.publish`
        returns."""
        host = StdioHost(mcp.get_context().session)
        return await _in_worker(lambda: result(lambda: plans.publish(plan_id, steps, host)))
    mcp.tool()(okfy_plan_publish)
