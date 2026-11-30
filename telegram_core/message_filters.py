from dataclasses import dataclass


@dataclass(frozen=True)
class TimeWindow:
    hours: int | None = None

    def __post_init__(self) -> None:
        if self.hours is not None and self.hours <= 0:
            raise ValueError("The time window must be greater than zero hours.")


@dataclass(frozen=True)
class MessageFilters:
    window: TimeWindow
    last_n: int | None = None
    unread_only: bool = False

    def __post_init__(self) -> None:
        if self.last_n is not None and self.last_n <= 0:
            raise ValueError("The message limit must be greater than zero.")
        if self.last_n is None and self.window.hours is None and not self.unread_only:
            raise ValueError("Specify a message limit, a time window, or unread_only=true.")
