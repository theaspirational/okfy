"""The Host of `okfy.publication`, for the one private stdio client that keeps the intents.

Only `OKFY_PUBLICATION_SCRATCH` turns this on (`__main__`). The intent goes to that client as a
JSON-RPC request on the connection the tool call came in on, and the publication goes on only after
its `{"stored": true}`. Request ids, matching the answer and end of input are the SDK's
(`ServerSession.send_request`). What is ours, and why the SDK does not already do it:

* the worker thread: FastMCP runs a sync tool on the event loop, where a call that waits for the
  client's answer, or for the review lock, would stop the loop that has to read that answer;
* one time limit over sending AND waiting: the SDK's own covers only the waiting, so a client that
  stopped reading would hold the review lock for good;
* the check for a cancelled call when the worker thread is done: the SDK has answered that call, and
  a second answer is an AssertionError that ends the connection;
* the exact check of the answer.
"""
import inspect
from pathlib import Path
from typing import Annotated, Any

import anyio
import anyio.from_thread
import anyio.lowlevel
import anyio.to_thread
from mcp.types import Request
from pydantic import Field, RootModel

from okfy import publication

SCRATCH_ENV = "OKFY_PUBLICATION_SCRATCH"
METHOD, COMMAND = "host/command", "okfy/publication-record"
RECORD_SECONDS = 30
_NEED_ATTEMPT = ("a change on this connection needs `attempt`, a fresh lowercase hyphenated "
                 "UUID the host has stored; nothing was written")


class StdioHost:
    """One per tool call; an `okfy.publication.Host`."""

    def __init__(self, attempt, scratch: Path, session):
        self.attempt, self.scratch, self._session = attempt, scratch, session

    def require_attempt(self) -> None:
        if not isinstance(self.attempt, str) or not publication.UUID_RE.fullmatch(self.attempt):
            raise ValueError(_NEED_ATTEMPT)

    def record(self, intent: dict) -> None:
        """Called by `publication` in the worker thread. Anything but the exact answer raises."""
        anyio.from_thread.run(self._record, intent)

    async def _record(self, intent: dict) -> None:
        request = Request[dict[str, Any], str](
            method=METHOD, params={"command": COMMAND, "intent": intent})
        with anyio.fail_after(RECORD_SECONDS):
            answer = (await self._session.send_request(request, RootModel[Any])).root
        # `is True`: 1 == True, and only the literal is the contract.
        if not isinstance(answer, dict) or set(answer) != {"stored"} or answer["stored"] is not True:
            raise RuntimeError("the host did not confirm that it stored the intent")


def check_scratch(value: str, bundle_root: Path | None) -> Path:
    """Refuse at start: falling back to the unpublished write is what the caller opted out of."""
    path = Path(value)
    if not value or not path.is_absolute() or not path.is_dir():
        raise ValueError(f"{SCRATCH_ENV} must name an existing directory by absolute path")
    path = path.resolve()
    if bundle_root is not None and path.is_relative_to(bundle_root.resolve()):
        raise ValueError(f"{SCRATCH_ENV} must be outside the served bundle")
    return path


async def _in_worker(call):
    try:
        return await anyio.to_thread.run_sync(call)
    finally:                            # also when `call` raised: that would be an answer too
        await anyio.lowlevel.checkpoint_if_cancelled()


def off_loop(mcp, scratch: Path, run, tool):
    """Register `tool` (its name, text and parameters) as an async twin that calls
    `run(host, **arguments)` in a worker thread. `run=None`: a tool that publishes nothing but
    takes the review lock, so it must not wait for it on the loop either."""
    signature = inspect.signature(tool, eval_str=True)

    async def twin(**arguments):
        if run is None:
            return await _in_worker(lambda: tool(**arguments))
        host = StdioHost(arguments.pop("attempt", None), scratch, mcp.get_context().session)
        return await _in_worker(lambda: run(host, **arguments))

    if run is not None:
        attempt = inspect.Parameter(
            "attempt", inspect.Parameter.KEYWORD_ONLY, default=None,
            annotation=Annotated[str | None, Field(
                description="Set by the host: the fresh lowercase UUID it stored for this "
                            "publication attempt. Required: without one, and for a "
                            "proposal-only concept, the call is refused and nothing is "
                            "written or filed.")])
        signature = signature.replace(parameters=[*signature.parameters.values(), attempt])
    twin.__name__, twin.__doc__, twin.__signature__ = tool.__name__, tool.__doc__, signature
    mcp.tool()(twin)
    return tool
