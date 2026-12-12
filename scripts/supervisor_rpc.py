"""The subset of Supervisor XML-RPC used by the private control socket."""

from contextlib import closing
from http.client import HTTPConnection, HTTPException
from pathlib import Path
import socket
import time
from typing import TypedDict
from xml.parsers.expat import ExpatError
from xmlrpc.client import Error, Fault, dumps, loads

from supervisor.states import ProcessStates, getProcessStateDescription


MAX_STOP_SECONDS = 120


class ProcessInfo(TypedDict):
    name: str
    group: str
    pid: int
    statename: str
    exitstatus: int


def process_info(data) -> ProcessInfo:
    if (
        not isinstance(data, dict)
        or not all(isinstance(data.get(k), str) and data[k] for k in ("name", "group", "statename"))
        or type(data.get("pid")) is not int
        or data["pid"] < 0
        or type(data.get("state")) is not int
        or data["state"] == ProcessStates.UNKNOWN
        or getProcessStateDescription(data["state"]) != data["statename"]
        or (data["state"] == ProcessStates.RUNNING and not data["pid"])
        or type(data.get("exitstatus")) is not int
    ):
        raise RuntimeError("invalid supervisord process information")
    return ProcessInfo(
        name=data["name"],
        group=data["group"],
        pid=data["pid"],
        statename=data["statename"],
        exitstatus=data["exitstatus"],
    )


class ReplySocket(socket.socket):
    """Keep a slow stream of partial HTTP reads within the original deadline."""

    def __init__(self, deadline):
        super().__init__(socket.AF_UNIX, socket.SOCK_STREAM)
        self.deadline = deadline

    def remaining(self):
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("supervisord RPC deadline exceeded")
        return seconds

    def recv_into(self, buffer, nbytes=0, flags=0):
        self.settimeout(self.remaining())
        return super().recv_into(buffer, nbytes, flags)


class UnixConnection(HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.path = path
        self.deadline = time.monotonic() + timeout

    def connect(self):
        sock = ReplySocket(self.deadline)
        self.sock = sock
        sock.settimeout(sock.remaining())
        sock.connect(str(self.path))


class SupervisorRPC:
    """One request per connection. Never replay an action after a lost reply."""

    def __init__(self, path: Path, query_timeout: float):
        self.path = path
        self.query_timeout = query_timeout

    def _call(self, method, *args, timeout=None):
        body = dumps(args, methodname="supervisor." + method).encode()
        limit = self.query_timeout if timeout is None else timeout
        try:
            with closing(UnixConnection(self.path, limit)) as connection:
                connection.request(
                    "POST", "/RPC2", body, {"Content-Type": "text/xml", "Connection": "close"}
                )
                with connection.getresponse() as response:
                    if response.status != 200:
                        raise RuntimeError(f"supervisord {method}: HTTP {response.status}")
                    params, method_name = loads(response.read())
        except TimeoutError as exc:
            raise TimeoutError(f"supervisord {method} timed out after {limit:g}s") from exc
        except Fault:
            raise  # Reconciliation uses the original BAD_NAME and NOT_RUNNING codes.
        except (
            Error,
            HTTPException,
            ExpatError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
        ) as exc:
            raise RuntimeError(
                f"invalid supervisord {method} reply ({type(exc).__name__})"
            ) from exc
        if method_name is not None or len(params) != 1:
            raise RuntimeError(f"invalid supervisord {method} result")
        return params[0]

    def getPID(self) -> int:
        pid = self._call("getPID")
        if type(pid) is not int or pid <= 0:
            raise RuntimeError("invalid supervisord PID")
        return pid

    def getProcessInfo(self, name: str) -> ProcessInfo:
        row = process_info(self._call("getProcessInfo", name))
        if row["name"] != name:
            raise RuntimeError("unexpected supervisord process name")
        return row

    def getAllProcessInfo(self) -> list[ProcessInfo]:
        data = self._call("getAllProcessInfo")
        if not isinstance(data, list):
            raise RuntimeError("invalid supervisord process list")
        rows = [process_info(item) for item in data]
        if len({row["name"] for row in rows}) != len(rows):
            raise RuntimeError("ambiguous supervisord process names")
        return rows

    def reloadConfig(self) -> list[list[list[str]]]:
        changes = self._call("reloadConfig", timeout=10)
        if (
            not isinstance(changes, list)
            or len(changes) != 1
            or not isinstance(changes[0], list)
            or len(changes[0]) != 3
            or not all(
                isinstance(names, list) and all(isinstance(n, str) and n for n in names)
                for names in changes[0]
            )
        ):
            raise RuntimeError("invalid supervisord group changes")
        groups = [group for names in changes[0] for group in names]
        if len(set(groups)) != len(groups):
            raise RuntimeError("conflicting supervisord group changes")
        return changes

    def _action(self, name, *args, timeout=None) -> bool:
        if self._call(name, *args, timeout=timeout) is not True:
            raise RuntimeError(f"supervisord did not confirm {name}")
        return True

    def startProcess(self, name, wait):
        return self._action("startProcess", name, wait, timeout=30 if wait else None)

    def stopProcess(self, name, wait):
        # The longest permitted manifest grace period must finish before our deadline.
        return self._action(
            "stopProcess", name, wait, timeout=MAX_STOP_SECONDS + 5 if wait else None
        )

    def addProcessGroup(self, name):
        return self._action("addProcessGroup", name)

    def removeProcessGroup(self, name):
        return self._action("removeProcessGroup", name)

    def shutdown(self):
        return self._action("shutdown")
