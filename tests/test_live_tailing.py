from datetime import datetime

import pytest

from logmerger.file_reading import JsonlFileReader
from logmerger.live_tailing import (
    FollowedLine,
    InitialHistorySorter,
    LiveBatch,
    LiveLine,
    LiveLineUpdate,
    LiveRecordParser,
    LiveRow,
    LiveTailFeed,
    PathFollower,
    StdoutLiveSink,
    TimedEntryBatcher,
)
import logmerger.logmerger as logmerger_module
from logmerger.logmerger import LogMergerApplication, make_argument_parser
from logmerger.timestamp_wrapper import TimestampedLineTransformer


def parse_tail_args(*args):
    return make_argument_parser().parse_args([*args])


def test_tail_cli_accepts_positive_duration_and_one_text_file(tmp_path):
    log_file = tmp_path / "app.log"
    log_file.write_text("", encoding="utf-8")

    app = LogMergerApplication(parse_tail_args("--tail", "15m", str(log_file)))

    assert app.tail_duration == "15m"
    assert isinstance(app.tail_start_time, datetime)


@pytest.mark.parametrize("duration", ["0s", "-1m", "15", "15w", "1.5h"])
def test_tail_cli_rejects_invalid_duration(tmp_path, duration):
    log_file = tmp_path / "app.log"
    log_file.touch()

    with pytest.raises(ValueError, match="positive duration"):
        LogMergerApplication(parse_tail_args(f"--tail={duration}", str(log_file)))


@pytest.mark.parametrize(
    "tail_options, files, message",
    [
        (("--tail", "1m"), ("one.log", "two.log"), "exactly one"),
        (("--tail", "1m", "--start", "2024-01-01"), ("one.log",), "--start"),
        (("--tail", "1m", "--end", "2024-01-01"), ("one.log",), "--end"),
        (("--tail", "1m", "--autoclip"), ("one.log",), "--autoclip"),
        (("--tail", "1m", "--csv", "out.csv"), ("one.log",), "--csv"),
        (("--tail", "1m", "--output", "out.txt"), ("one.log",), "--output"),
        (("--tail", "1m", "--demo"), ("one.log",), "--demo"),
        (("--tail", "1m"), ("one.csv",), "file type"),
        (("--tail", "1m"), ("one.log.gz",), "file type"),
    ],
)
def test_tail_cli_rejects_incompatible_options(tail_options, files, message):
    args = parse_tail_args(*tail_options, *files)

    with pytest.raises(ValueError, match=message):
        LogMergerApplication(args)


def test_path_follower_preserves_initial_snapshot_boundary(tmp_path):
    log_file = tmp_path / "app.log"
    log_file.write_bytes(b"first\npartial")
    follower = PathFollower(log_file)

    assert follower.read_available() == [FollowedLine("first", True)]

    with log_file.open("ab") as log:
        log.write(b" completed\nnext\nunfinished")

    assert follower.read_available() == [
        FollowedLine("partial completed", False),
        FollowedLine("next", False),
    ]
    follower.close()


def test_path_follower_handles_empty_file_and_partial_multibyte_line(tmp_path):
    log_file = tmp_path / "empty.log"
    log_file.touch()
    follower = PathFollower(log_file)

    assert follower.read_available() == []
    with log_file.open("ab") as log:
        log.write(b"price: \xe2\x82")
    assert follower.read_available() == []

    with log_file.open("ab") as log:
        log.write(b"\xac\n")
    assert follower.read_available() == [FollowedLine("price: €", False)]
    follower.close()


def test_path_follower_incrementally_decodes_utf16_across_reads(tmp_path):
    log_file = tmp_path / "utf16.log"
    log_file.write_bytes("one\npartial".encode("utf-16"))
    follower = PathFollower(log_file, encoding="utf-16", read_size=3)
    lines = []
    while not follower.initial_snapshot_complete:
        lines.extend(follower.read_available())
    assert lines == [FollowedLine("one", True)]
    with log_file.open("ab") as log:
        log.write(" completed\n".encode("utf-16-le"))
    lines = []
    while follower._position < log_file.stat().st_size:
        lines.extend(follower.read_available())
    assert lines == [FollowedLine("partial completed", False)]
    follower.close()


def test_path_follower_restarts_after_truncation_and_discards_old_fragment(tmp_path):
    log_file = tmp_path / "app.log"
    log_file.write_bytes(b"old complete\nincomplete")
    follower = PathFollower(log_file)

    assert follower.read_available() == [FollowedLine("old complete", True)]
    log_file.write_bytes(b"new\n")

    assert follower.read_available() == [FollowedLine("new", False)]
    follower.close()


def test_path_follower_tracks_replacement_and_temporary_disappearance(tmp_path):
    log_file = tmp_path / "app.log"
    replacement = tmp_path / "replacement.log"
    log_file.write_bytes(b"old\nfragment")
    follower = PathFollower(log_file)

    assert follower.read_available() == [FollowedLine("old", True)]
    log_file.unlink()
    assert follower.read_available() == []
    replacement.write_bytes(b"replacement\n")
    replacement.replace(log_file)

    assert follower.read_available() == [FollowedLine("replacement", False)]
    follower.close()
    assert follower._file is None


def test_path_follower_close_stops_reads(tmp_path):
    log_file = tmp_path / "app.log"
    log_file.write_text("line\n", encoding="utf-8")
    follower = PathFollower(log_file)
    follower.close()

    assert follower.read_available() == []


def test_live_parser_filters_initial_history_but_keeps_late_live_records():
    cutoff = datetime(2024, 1, 1)
    parser = LiveRecordParser("app.log", cutoff=cutoff)

    assert parser.process(FollowedLine("2023-12-31 23:59:59 too old", True)) is None
    recent = parser.process(FollowedLine("2024-01-01 00:00:00 recent", True))
    continuation = parser.process(FollowedLine("  detail", True))
    late_live = parser.process(FollowedLine("2023-12-30 00:00:00 live arrival", False))

    assert recent is not None
    assert recent.timestamp == datetime(2024, 1, 1)
    assert recent.text == "recent"
    assert continuation is not None and continuation.is_continuation
    assert late_live is not None and late_live.timestamp == datetime(2023, 12, 30)
    assert not late_live.is_initial


def test_live_parser_honors_ignore_non_timestamped():
    parser = LiveRecordParser("app.log", ignore_non_timestamped=True)
    assert parser.process(FollowedLine("2024-01-01 00:00:00 message", False)) is not None

    assert parser.process(FollowedLine("continuation", False)) is None


def test_live_parser_normalizes_jsonl_records_and_reports_invalid_json(tmp_path):
    path = tmp_path / "app.jsonl"
    parser = LiveRecordParser(path, jsonl=True)
    record = FollowedLine(
        '{"time":"2024-01-01 00:00:00","level":"INFO","message":"hello"}',
        False,
    )

    update = parser.process(record)

    assert update is not None
    assert update.timestamp == datetime(2024, 1, 1)
    assert update.text == "level: INFO\nmessage: hello"
    with pytest.raises(ValueError, match="invalid JSONL record"):
        parser.process(FollowedLine('{"time":', False))
    with pytest.raises(ValueError, match="missing or invalid timestamp"):
        parser.process(FollowedLine('{"message":"missing time"}', False))


def test_jsonl_reader_public_timestamp_helpers():
    record = {"time": "2024-01-01 00:00:00", "level": "INFO", "message": "hello"}

    timestamp_key, timestamp_value = JsonlFileReader.find_jsonl_timestamp_field(record)

    assert (timestamp_key, timestamp_value) == ("time", "2024-01-01 00:00:00")
    assert JsonlFileReader.find_jsonl_timestamp_field({"time": "not a timestamp"}, "time") == (
        "time",
        "not a timestamp",
    )
    assert JsonlFileReader.find_jsonl_timestamp_field({"message": "hello"}, "time") == ("time", "")
    assert JsonlFileReader.format_jsonl_record(record, timestamp_key, timestamp_value) == (
        "2024-01-01 00:00:00 level: INFO\nmessage: hello"
    )

    with pytest.raises(ValueError, match="Could not find timestamp"):
        JsonlFileReader.find_jsonl_timestamp_field({"message": "no timestamp"})


def test_live_parser_defers_transformer_detection_and_uses_custom_formats():
    parser = LiveRecordParser("custom.log")
    assert parser.transformer is None
    assert parser.process(FollowedLine("header", True)) is None
    assert parser.transformer is None

    TimestampedLineTransformer.make_custom_transformers(r"(\w+ - )((...) )")
    update = parser.process(FollowedLine("INFO - 2024-01-01 00:00:00 message", False))

    assert update is not None
    assert update.timestamp == datetime(2024, 1, 1)
    assert update.text == "INFO - message"


def test_initial_history_sorter_uses_bounded_out_of_order_window():
    sorter = InitialHistorySorter(window=2)
    assert sorter.add(LiveLineUpdate(datetime(2024, 1, 3), "third", False, True)) == []
    assert sorter.add(LiveLineUpdate(datetime(2024, 1, 1), "first", False, True)) == []
    emitted = sorter.add(LiveLineUpdate(datetime(2024, 1, 2), "second", False, True))

    assert [row.content for row in emitted] == ["first"]
    assert [row.content for row in sorter.finish()] == ["second", "third"]


def test_timed_batcher_sorts_groups_and_flushes_while_idle():
    now = [0.0]
    batcher = TimedEntryBatcher(interval=1.0, clock=lambda: now[0])
    batcher.push(LiveLineUpdate(datetime(2024, 1, 2), "second", False, False))
    batcher.push(LiveLineUpdate(datetime(2024, 1, 1), "first", False, False))
    batcher.push(LiveLineUpdate(datetime(2024, 1, 1), "continued", True, False))

    assert batcher.flush_if_due() is None
    now[0] = 1.0
    batch = batcher.flush_if_due()

    assert batch is not None
    assert [row.timestamp for row in batch.rows] == [datetime(2024, 1, 1), datetime(2024, 1, 2)]
    assert batch.rows[0].content == "first\ncontinued"
    assert batch.rows[0].lines[1].is_continuation


def test_timed_batcher_push_flushes_due_batch_before_new_event():
    now = [0.0]
    batcher = TimedEntryBatcher(interval=1.0, clock=lambda: now[0])
    batcher.push(LiveLineUpdate(datetime(2024, 1, 1), "first", False, False))
    now[0] = 1.0

    flushed = batcher.push(LiveLineUpdate(datetime(2024, 1, 2), "second", False, False))

    assert len(flushed) == 1
    assert flushed[0].rows[0].content == "first"
    assert batcher.flush().rows[0].content == "second"


def test_live_tail_feed_emits_sorted_initial_history_then_unfiltered_live_entry(tmp_path):
    log_file = tmp_path / "app.log"
    log_file.write_text(
        "2024-01-02 00:00:00 newer\n2024-01-01 00:00:00 cutoff\n",
        encoding="utf-8",
    )
    now = [0.0]
    feed = LiveTailFeed(
        log_file,
        cutoff=datetime(2024, 1, 1),
        read_size=12,
        batch_interval=1.0,
        clock=lambda: now[0],
    )

    initial_batches = []
    while not feed.follower.initial_snapshot_complete:
        initial_batches.extend(feed.poll())
    initial_batches.extend(feed.poll())
    assert [row.content for batch in initial_batches for row in batch.rows] == ["cutoff", "newer"]

    with log_file.open("a", encoding="utf-8") as log:
        log.write("2023-12-31 00:00:00 late live\n")
    while feed.follower._position < log_file.stat().st_size:
        assert feed.poll() == []
    now[0] = 1.0
    live_batches = feed.poll()

    assert len(live_batches) == 1
    assert live_batches[0].rows[0].content == "late live"
    feed.close()


def test_live_tail_feed_buffers_partial_jsonl_until_record_is_complete(tmp_path):
    log_file = tmp_path / "app.jsonl"
    log_file.touch()
    now = [0.0]
    feed = LiveTailFeed(
        log_file,
        cutoff=datetime(2024, 1, 1),
        jsonl=True,
        clock=lambda: now[0],
    )
    assert feed.poll() == []

    with log_file.open("a", encoding="utf-8") as log:
        log.write('{"time":"2024-01-01 00:00:00","message":"partial"')
    assert feed.poll() == []
    with log_file.open("a", encoding="utf-8") as log:
        log.write("}\n")
    assert feed.poll() == []
    now[0] = 1.0
    batches = feed.poll()

    assert len(batches) == 1
    assert batches[0].rows[0].content == "message: partial"
    feed.close()


def test_feed_redetects_timestamp_format_after_replacement(tmp_path):
    path = tmp_path / "app.jsonl"
    path.write_text('{"time":"2024-01-01 00:00:00","msg":"old"}\n', encoding="utf-8")
    now = [0.0]
    feed = LiveTailFeed(path, cutoff=datetime(2023, 1, 1), jsonl=True, clock=lambda: now[0])
    assert feed.poll()[0].rows[0].content == "msg: old"
    replacement = tmp_path / "new.jsonl"
    replacement.write_text('{"stamp":1704067200,"msg":"new"}\n', encoding="utf-8")
    path.rename(tmp_path / "rotated.jsonl")
    replacement.replace(path)
    assert feed.poll() == []
    now[0] = 1.0
    assert feed.poll()[0].rows[0].content == "msg: new"
    feed.close()


def test_stdout_live_sink_keeps_continuations_aligned_and_appends_late_updates():
    from io import StringIO

    output = StringIO()
    sink = StdoutLiveSink("app.log", writer=output, width=80, line_numbers=True)
    timestamp = datetime(2024, 1, 1)

    sink.write_batch(
        LiveBatch((LiveRow(timestamp, (LiveLine("message", False), LiveLine("stack", True))),))
    )
    sink.write_batch(LiveBatch((LiveRow(timestamp, (LiveLine("late detail", True),)),)))

    lines = output.getvalue().splitlines()
    assert lines[0].startswith("line  timestamp")
    assert lines[1].startswith("1     2024-01-01 00:00:00.000")
    assert lines[2].startswith("      ") and lines[2].endswith("stack")
    assert lines[3].startswith("      ") and lines[3].endswith("late detail")


def test_stdout_live_line_numbers_are_not_right_justified():
    from io import StringIO

    output = StringIO()
    sink = StdoutLiveSink("app.log", writer=output, line_numbers=True)
    sink._row_number = 9999
    sink.write_batch(LiveBatch((LiveRow(datetime(2024, 1, 1), (LiveLine("message", False),)),)))
    assert output.getvalue().splitlines()[1].startswith("10000  2024-")


def test_tail_application_routes_stdout_mode_to_live_sink(tmp_path, monkeypatch, capsys):
    log_file = tmp_path / "app.log"
    log_file.touch()
    timestamp = datetime(2024, 1, 1)

    class OneBatchFeed:
        def __init__(self, path, **kwargs):
            assert path == str(log_file)
            assert kwargs["jsonl"] is False

        def iter_batches(self):
            yield LiveBatch((LiveRow(timestamp, (LiveLine("hello", False),)),))

        def close(self):
            pass

    monkeypatch.setattr(logmerger_module, "LiveTailFeed", OneBatchFeed)
    args = parse_tail_args("--tail", "15m", "--output", "-", "--line_numbers", str(log_file))
    app = LogMergerApplication(args)
    app.run()

    output = capsys.readouterr().out
    assert "timestamp" in output
    assert str(log_file) in output
    assert "hello" in output
    assert "1     2024-01-01" in output


def test_piped_tail_cli_selects_stdout_live_mode(tmp_path, monkeypatch, capsys):
    log_file = tmp_path / "app.log"
    log_file.touch()

    class OneBatchFeed:
        def __init__(self, path, **kwargs):
            assert path == str(log_file)

        def iter_batches(self):
            yield LiveBatch((LiveRow(datetime(2024, 1, 1), (LiveLine("piped", False),)),))

        def close(self):
            pass

    monkeypatch.setattr(logmerger_module, "LiveTailFeed", OneBatchFeed)
    monkeypatch.setattr(
        "sys.argv",
        ["logmerger", "--tail", "15m", str(log_file)],
    )

    logmerger_module.main()

    assert "piped" in capsys.readouterr().out


def test_tail_cli_streams_live_data_to_pipe(tmp_path):
    import os
    from pathlib import Path
    from queue import Queue
    import subprocess
    import sys
    from threading import Thread

    log_file = tmp_path / "app.log"
    log_file.touch()
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    process = subprocess.Popen(
        [sys.executable, "-m", "logmerger.logmerger", "--tail", "15m", "--line_numbers", str(log_file)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    output = Queue()

    def read_output():
        for line in process.stdout:
            output.put(line)

    reader = Thread(target=read_output, daemon=True)
    reader.start()
    try:
        with log_file.open("a", encoding="utf-8") as log:
            log.write(datetime.now().strftime("%Y-%m-%d %H:%M:%S") + " live pipe\n")
        header = output.get(timeout=10)
        row = output.get(timeout=10)
        assert header.startswith("line  timestamp")
        assert row.startswith("1     ")
        assert "live pipe" in row
    finally:
        process.terminate()
        process.wait(timeout=10)
        reader.join(timeout=10)
        process.stdout.close()
        process.stderr.close()