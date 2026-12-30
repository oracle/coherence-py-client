# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from __future__ import annotations

from enum import Enum, IntEnum


class Timeout(IntEnum):
    NONE = -1
    """A special timeout value to indicate that this task or request can run indefinitely."""

    DEFAULT = 0
    """A special timeout value to indicate that the corresponding service's default timeout value should be used."""


class Schedule(Enum):
    STANDARD = 0
    """Scheduling value indicating that this task is to be queued and execute in a natural (based on the request
    arrival time) order."""

    FIRST = 1
    """Scheduling value indicating that this task is to be queued in front of any equal or lower scheduling priority
    tasks and executed as soon as any of the worker threads become available."""

    IMMEDIATE = 2
    """Scheduling value indicating that this task is to be immediately executed by any idle worker thread; if all
    of them are active, a new thread will be created to execute this task."""


class _PriorityTask:
    """Shared server-side settings for PriorityFilter and PriorityProcessor."""

    def __init__(self, execution_timeout: int, request_timeout: int, scheduling_priority: Schedule) -> None:
        if not isinstance(scheduling_priority, Schedule):
            raise TypeError("Expected a Schedule")
        for timeout in (execution_timeout, request_timeout):
            if type(timeout) not in (int, Timeout) or not -1 <= timeout < 2**63:
                raise ValueError("Task timeouts must be milliseconds in [-1, 2**63 - 1]")
        self.schedulingPriority: int = scheduling_priority.value
        self.executionTimeout = int(execution_timeout)
        self.requestTimeout = int(request_timeout)
