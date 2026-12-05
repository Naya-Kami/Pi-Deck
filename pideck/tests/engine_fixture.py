"""Replace external container commands in tests that exercise the local app registry."""

from contextlib import contextmanager, ExitStack
from subprocess import CompletedProcess
from unittest.mock import patch

from runtime import ContainerRuntime


def command(runtime, args, timeout=120):
    output = ""
    if args[0] == "create":
        output = args[args.index("--name") + 1]
    elif args[0] == "logs":
        output = "start\nready\nserving"
    elif args[0] == "inspect" and args[2] == "{{.State.Status}}":
        name = args[-1].removeprefix("pideck-")
        output = runtime._state["apps"][name]["status"]
    return CompletedProcess(args, 0, stdout=output, stderr="")


@contextmanager
def isolated_engine():
    with ExitStack() as stack:
        stack.enter_context(patch.object(ContainerRuntime, "_detect_engine", return_value="docker"))
        stack.enter_context(patch.object(ContainerRuntime, "_run_cmd", command))
        stack.enter_context(patch.object(ContainerRuntime, "_is_host_port_busy", return_value=False))
        stack.enter_context(patch("runtime.load_bundled_image"))
        yield
