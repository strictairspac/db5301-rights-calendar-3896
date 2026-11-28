from enum import StrEnum


class Role(StrEnum):
    OPERATOR = 'operator'
    REVIEWER = 'reviewer'
    VIEWER = 'viewer'


class Status(StrEnum):
    QUEUED = 'queued'
    RUNNING = 'running'
    COMPLETE = 'complete'
    FAILED = 'failed'


class TicketStatus(StrEnum):
    SIGNED = 'signed'
    HELD = 'held'


class TicketSource(StrEnum):
    SIGN = 'sign'
    RESTORE = 'restore'
