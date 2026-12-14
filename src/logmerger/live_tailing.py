from __future__ import annotations

import codecs
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import sys
import textwrap
import time
from typing import Callable, Iterator

from logmerger.file_reading import JsonlFileReader
from logmerger.timestamp_wrapper import TimestampedLineTransformer


DEFAULT_READ_SIZE = 64 * 1024


@dataclass(frozen=True, slots=True)
class FollowedLine:
    text: str
    is_initial: bool


class PathFollower:
    """Read complete physical lines from a path as it is appended or replaced."""

    def __init__(
        self,
        path: str | Path,
        encoding: str = "utf-8",
        poll_interval: float = 0.1,
        sleep: Callable[[float], None] = time.sleep,
        read_size: int = DEFAULT_READ_SIZE,
    ):
        self.path = Path(path)
        self.encoding = encoding
        self.poll_interval = poll_interval
        self.sleep = sleep
        if read_size <= 0:
            raise ValueError("read size must be positive")
        self.read_size = read_size
        self._file = None
        self._identity: tuple[int, int] | None = None
        self._position = 0
        self._pending = ""
        self._decoder = codecs.getincrementaldecoder(encoding)()
        self._startup_identity: tuple[int, int] | None = None
        self._startup_boundary = 0
        self._started = False
        self._closed = False
        self.generation = 0

    @staticmethod
    def _file_identity(stat_result) -> tuple[int, int]:
        return stat_result.st_dev, stat_result.st_ino

    def _open_binary_file(self):
        if os.name != "nt":
            return self.path.open("rb")
        else:
            return self._open_binary_file_windows()

    def _open_binary_file_windows(self):
        import ctypes
        import msvcrt
        from ctypes import wintypes

        create_file = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
        create_file.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        )
        create_file.restype = wintypes.HANDLE
        handle = create_file(str(self.path), 0x80000000, 0x7, None, 3, 0x80, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        file_descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        return os.fdopen(file_descriptor, "rb")

    def _close_file(self, discard_pending: bool = True) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None
        self._identity = None
        if discard_pending:
            self._pending = ""
            self._decoder.reset()

    def _open_path(self, initial: bool) -> None:
        file_obj = self._open_binary_file()
        opened_stat = os.fstat(file_obj.fileno())
        self._file = file_obj
        self._identity = self._file_identity(opened_stat)
        self._position = 0
        self._pending = ""
        self._decoder.reset()
        if initial:
            self._startup_identity = self._identity
            self._startup_boundary = opened_stat.st_size
            self._started = True
        else:
            self.generation += 1
            self._startup_identity = None

    def read_available(self) -> list[FollowedLine]:
        """Return all complete lines currently available without blocking."""
        if self._closed:
            return []

        try:
            path_stat = self.path.stat()
        except FileNotFoundError:
            self._close_file()
            self._startup_identity = None
            return []

        path_identity = self._file_identity(path_stat)
        if self._file is None or path_identity != self._identity:
            initial = not self._started
            self._close_file()
            try:
                self._open_path(initial=initial)
            except FileNotFoundError:
                return []
            path_stat = os.fstat(self._file.fileno())

        if path_stat.st_size < self._position:
            self._file.seek(0)
            self._position = 0
            self._pending = ""
            self._decoder.reset()
            self._startup_identity = None
            self.generation += 1

        available = min(path_stat.st_size - self._position, self.read_size)
        if available <= 0:
            return []

        is_initial = self._identity == self._startup_identity and self._position < self._startup_boundary
        if is_initial:
            available = min(available, self._startup_boundary - self._position)
        chunk = self._file.read(available)
        self._position += len(chunk)
        buffer = self._pending + self._decoder.decode(chunk)
        lines: list[FollowedLine] = []
        cursor = 0
        while True:
            newline = buffer.find("\n", cursor)
            if newline < 0:
                break
            raw_line = buffer[cursor:newline]
            if raw_line.endswith("\r"):
                raw_line = raw_line[:-1]
            lines.append(FollowedLine(raw_line, is_initial))
            cursor = newline + 1

        self._pending = buffer[cursor:]
        return lines

    @property
    def initial_snapshot_complete(self) -> bool:
        return self._started and (
            self._startup_identity is None or self._position >= self._startup_boundary
        )

    def _has_unread_bytes(self) -> bool:
        try:
            return self.path.stat().st_size > self._position
        except FileNotFoundError:
            return False

    def iter_lines(self) -> Iterator[FollowedLine]:
        try:
            while not self._closed:
                yield from self.read_available()
                if not self._closed and not self._has_unread_bytes():
                    self.sleep(self.poll_interval)
        finally:
            self.close()

    def close(self) -> None:
        self._closed = True
        self._close_file()

    def __enter__(self) -> PathFollower:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


@dataclass(frozen=True, slots=True)
class LiveLine:
    text: str
    is_continuation: bool


@dataclass(frozen=True, slots=True)
class LiveRow:
    timestamp: datetime
    lines: tuple[LiveLine, ...]

    @property
    def content(self) -> str:
        return "\n".join(line.text for line in self.lines)


@dataclass(frozen=True, slots=True)
class LiveBatch:
    rows: tuple[LiveRow, ...]


@dataclass(frozen=True, slots=True)
class LiveLineUpdate:
    timestamp: datetime
    text: str
    is_continuation: bool
    is_initial: bool


class LiveRecordParser:
    def __init__(
        self,
        path: str | Path,
        *,
        jsonl: bool = False,
        cutoff: datetime | None = None,
        ignore_non_timestamped: bool = False,
    ):
        self.path = Path(path)
        self.jsonl = jsonl
        self.cutoff = cutoff
        self.ignore_non_timestamped = ignore_non_timestamped
        self.transformer: TimestampedLineTransformer | None = None
        self._json_timestamp_key: str | None = None
        self._line_number = 0
        self._current_timestamp: datetime | None = None
        self._current_visible = False

    def reset(self) -> None:
        self.transformer = None
        self._json_timestamp_key = None
        self._line_number = 0
        self._current_timestamp = None
        self._current_visible = False

    def process(self, record: FollowedLine) -> LiveLineUpdate | None:
        self._line_number += 1
        line = record.text
        if self.jsonl:
            try:
                parsed_record = json.loads(line)
                self._json_timestamp_key, timestamp_value = JsonlFileReader.find_jsonl_timestamp_field(
                    parsed_record, self._json_timestamp_key
                )
                line = JsonlFileReader.format_jsonl_record(
                    parsed_record, self._json_timestamp_key, timestamp_value
                )
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                raise ValueError(
                    f"{self.path}: invalid JSONL record at line {self._line_number}: {exc}"
                ) from exc

        if self.transformer is None:
            try:
                self.transformer = TimestampedLineTransformer.make_transformer_from_sample_line(line)
            except ValueError:
                timestamp, content = None, f" {line}".rstrip()
            else:
                timestamp, content = self.transformer(line)
        else:
            try:
                timestamp, content = self.transformer(line)
            except ValueError as exc:
                raise ValueError(
                    f"{self.path}: invalid timestamp at line {self._line_number}: {exc}"
                ) from exc

        if self.jsonl and timestamp is None:
            raise ValueError(
                f"{self.path}: invalid JSONL record at line {self._line_number}: missing or invalid timestamp"
            )

        if timestamp is not None:
            self._current_timestamp = timestamp
            self._current_visible = (
                not record.is_initial or self.cutoff is None or timestamp >= self.cutoff
            )
            event_timestamp = timestamp
            is_continuation = False
            visible = self._current_visible
        else:
            event_timestamp = self._current_timestamp or datetime.min
            is_continuation = True
            visible = not record.is_initial or self._current_visible

        if not visible or (is_continuation and self.ignore_non_timestamped):
            return None
        return LiveLineUpdate(event_timestamp, content, is_continuation, record.is_initial)


class InitialHistorySorter:
    """Sort initial records with a bounded window matching the batch collapser."""

    def __init__(self, window: int = 40):
        self.window = window
        self._rows: dict[datetime, list[LiveLine]] = {}

    def add(self, update: LiveLineUpdate) -> list[LiveRow]:
        row_lines = self._rows.setdefault(update.timestamp, [])
        row_lines.append(LiveLine(update.text, update.is_continuation))
        if len(self._rows) <= self.window:
            return []
        return [self._pop_earliest()]

    def _pop_earliest(self) -> LiveRow:
        timestamp = min(self._rows)
        return LiveRow(timestamp, tuple(self._rows.pop(timestamp)))

    def finish(self) -> list[LiveRow]:
        rows = []
        while self._rows:
            rows.append(self._pop_earliest())
        return rows


class TimedEntryBatcher:
    def __init__(self, interval: float = 1.0, clock: Callable[[], float] = time.monotonic):
        if interval <= 0:
            raise ValueError("batch interval must be positive")
        self.interval = interval
        self.clock = clock
        self._pending: list[LiveLineUpdate] = []
        self._started_at: float | None = None

    def push(self, update: LiveLineUpdate) -> list[LiveBatch]:
        batches = []
        due_batch = self.flush_if_due()
        if due_batch is not None:
            batches.append(due_batch)
        if not self._pending:
            self._started_at = self.clock()
        self._pending.append(update)
        return batches

    def flush_if_due(self) -> LiveBatch | None:
        if self._pending and self.clock() - self._started_at >= self.interval:
            return self.flush()
        return None

    def flush(self) -> LiveBatch | None:
        if not self._pending:
            return None
        rows: list[LiveRow] = []
        for update in sorted(self._pending, key=lambda item: item.timestamp):
            line = LiveLine(update.text, update.is_continuation)
            if rows and rows[-1].timestamp == update.timestamp:
                rows[-1] = LiveRow(rows[-1].timestamp, (*rows[-1].lines, line))
            else:
                rows.append(LiveRow(update.timestamp, (line,)))
        self._pending = []
        self._started_at = None
        return LiveBatch(tuple(rows))


class LiveTailFeed:
    def __init__(
        self,
        path: str | Path,
        *,
        cutoff: datetime,
        encoding: str = "utf-8",
        jsonl: bool = False,
        ignore_non_timestamped: bool = False,
        poll_interval: float = 0.1,
        batch_interval: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        read_size: int = DEFAULT_READ_SIZE,
    ):
        self.follower = PathFollower(
            path,
            encoding=encoding,
            poll_interval=poll_interval,
            sleep=sleep,
            read_size=read_size,
        )
        self.parser = LiveRecordParser(
            path,
            jsonl=jsonl,
            cutoff=cutoff,
            ignore_non_timestamped=ignore_non_timestamped,
        )
        self.history_sorter = InitialHistorySorter()
        self.live_batcher = TimedEntryBatcher(batch_interval, clock)
        self.sleep = sleep
        self.poll_interval = poll_interval
        self._initial_history_finished = False
        self._generation = 0

    def _finish_initial_history(self) -> list[LiveRow]:
        if self._initial_history_finished:
            return []
        self._initial_history_finished = True
        return self.history_sorter.finish()

    def poll(self) -> list[LiveBatch]:
        batches: list[LiveBatch] = []
        history_rows: list[LiveRow] = []
        records = self.follower.read_available()
        if self.follower.generation != self._generation:
            self.parser.reset()
            self._generation = self.follower.generation
        for record in records:
            update = self.parser.process(record)
            if record.is_initial and not self._initial_history_finished:
                if update is not None:
                    history_rows.extend(self.history_sorter.add(update))
            else:
                history_rows.extend(self._finish_initial_history())
                if update is not None:
                    batches.extend(self.live_batcher.push(update))

        if not self._initial_history_finished and self.follower.initial_snapshot_complete:
            history_rows.extend(self._finish_initial_history())
        if history_rows:
            batches.insert(0, LiveBatch(tuple(history_rows)))

        due_batch = self.live_batcher.flush_if_due()
        if due_batch is not None:
            batches.append(due_batch)
        return batches

    def iter_batches(self) -> Iterator[LiveBatch]:
        try:
            while not self.follower._closed:
                batches = self.poll()
                if batches:
                    yield from batches
                elif not self.follower._has_unread_bytes():
                    self.sleep(self.poll_interval)
        finally:
            self.close()

    def close(self) -> None:
        self.follower.close()


class StdoutLiveSink:
    timestamp_width = 23

    def __init__(
        self,
        path: str | Path,
        *,
        writer=None,
        width: int = 0,
        line_numbers: bool = False,
    ):
        self.path = str(path)
        self.writer = writer or sys.stdout
        self.width = width or shutil.get_terminal_size((120, 24)).columns
        self.line_numbers = line_numbers
        self._row_number = 0
        self._header_written = False
        line_field_width = len("line") + 2 if line_numbers else 0
        self.content_width = max(1, self.width - line_field_width - self.timestamp_width - 2)

    def _write_header(self) -> None:
        if self._header_written:
            return
        parts = []
        if self.line_numbers:
            parts.append("line")
        parts.extend((f"{'timestamp':<{self.timestamp_width}}", self.path))
        self.writer.write("  ".join(parts) + "\n")
        self._header_written = True

    @staticmethod
    def _format_timestamp(timestamp: datetime) -> str:
        if timestamp == datetime.min:
            return ""
        return timestamp.strftime("%Y-%m-%d %H:%M:%S.%f")[:23]

    def _format_prefix(self, timestamp: str, row_number: int | None) -> str:
        parts = []
        if self.line_numbers:
            parts.append(f"{str(row_number) if row_number is not None else '':<4}")
        parts.extend((f"{timestamp:<{self.timestamp_width}}", ""))
        return "  ".join(parts)

    def write_batch(self, batch: LiveBatch) -> None:
        if not batch.rows:
            return
        self._write_header()
        for row in batch.rows:
            entry_number = None
            timestamp = self._format_timestamp(row.timestamp)
            first_entry_line = True
            for line in row.lines:
                text_lines = line.text.splitlines() or [""]
                for text_line in text_lines:
                    starts_entry = not line.is_continuation and first_entry_line
                    if starts_entry:
                        self._row_number += 1
                        entry_number = self._row_number
                        first_entry_line = False
                        prefix = self._format_prefix(timestamp, entry_number)
                    else:
                        prefix = self._format_prefix("", None)
                    wrapped = textwrap.wrap(
                        text_line,
                        width=self.content_width,
                        expand_tabs=False,
                        replace_whitespace=False,
                        drop_whitespace=False,
                        break_long_words=True,
                        break_on_hyphens=False,
                    ) or [""]
                    for wrapped_index, content in enumerate(wrapped):
                        line_prefix = prefix if wrapped_index == 0 else self._format_prefix("", None)
                        self.writer.write(f"{line_prefix}{content}\n")
        self.writer.flush()