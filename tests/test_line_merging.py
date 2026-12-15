from datetime import datetime, timedelta
from operator import itemgetter
from pprint import pprint
import pytest

from logmerger.multiline_log_handler import MultilineLogCollapser, WindowedSort
from .util import contains_list
from .logmerger_testing import LogMergerTestApp


def _run_merging_test(log_files, expected_lines, **kwargs):
    if not log_files:
        return
    print(log_files)
    log_merger = LogMergerTestApp(log_files, **kwargs)
    merged_lines = log_merger()
    pprint(merged_lines, width=200)
    pprint(expected_lines, width=200)
    assert contains_list(merged_lines, expected_lines)


@pytest.mark.parametrize(
    "log_files,expected_lines",
    [
        (
            ["files/log1.txt", "files/log2.txt"],
            [
                '2023-07-14 08:00:01.000 | WARN   Connection lost due to timeout                 | INFO   Request processed successfully',
                '2023-07-14 08:00:03.000 |                                                       | INFO   User authentication succeeded',
                '2023-07-14 08:00:04.000 | ERROR  Request processed unsuccessfully               |',
                '                        |  Something went wrong                                 |',
                '                        |  Traceback (last line is latest):                     |',
                '                        |      sample.py: line 32                               |',
                '                        |          divide(100, 0)                               |',
                '                        |      sample.py: line 8                                |',
                '                        |          return a / b                                 |',
                '                        |  ZeroDivisionError: division by zero                  |',
                '2023-07-14 08:00:06.000 | INFO   User authentication failed                     | DEBUG  Starting data synchronization',
            ],
        )
    ]
)
def test_merging(log_files, expected_lines):
    _run_merging_test(log_files, expected_lines)


@pytest.mark.parametrize(
    "log_file,expected_lines",
    [
        (
            "tests/log1_10_log_lines.txt",
            [
                '2023-07-14 08:00:01.000 | WARN   Connection lost due to timeout',
                '2023-07-14 08:00:04.000 | ERROR  Request processed unsuccessfully',
                '2023-07-14 08:00:06.000 | INFO   User authentication failed',
                '2023-07-14 08:00:08.000 | DEBUG  Starting data synchronization',
                '2023-07-14 08:00:11.000 | INFO   Processing incoming request',
                '                        | INFO   Processing incoming request (a little more...)',
                '2023-07-14 08:00:14.000 | DEBUG  Performing database backup',
                '2023-07-14 08:00:16.000 | WARN   Invalid input received: missing required field',
                '2023-07-14 08:00:19.000 | ERROR  Failed to connect to remote server',
                '2023-07-14 08:00:22.000 | INFO   Sending email notification',
            ]
        ),
        (
            "tests/log1_10_log_lines_ooo_duplicate_timestamp.txt",
            [
                '2023-07-14 08:00:11.000 | INFO   Processing incoming request',
                '                        | INFO   Processing incoming request (a little more...)',
                '                        | ERROR  Failed to connect to remote server (OOO ++)',
                '2023-07-14 08:00:14.000 | DEBUG  Performing database backup',
            ]
        ),
        (
            "tests/log1_10_log_lines_ooo_unique_timestamp.txt",
            [
                '2023-07-14 08:00:11.000 | INFO   Processing incoming request',
                '                        | INFO   Processing incoming request (a little more...)',
                '2023-07-14 08:00:12.000 | ERROR  Failed to connect to remote server (OOO)',
                '2023-07-14 08:00:14.000 | DEBUG  Performing database backup',
            ]
        ),
        (
            "tests/log1_10_log_lines_with_multiline.txt",
            [
                '2023-07-14 08:00:11.000 | INFO   Processing incoming request',
                '                        |  Something went wrong',
                '                        |  Traceback (last line is latest):',
                '                        |      sample.py: line 32',
                '                        |          divide(100, 0)',
                '                        |      sample.py: line 8',
                '                        |          return a / b',
                '                        |  ZeroDivisionError: division by zero',
                '                        | INFO   Processing incoming request (a little more...)',
                '                        | INFO   Processing incoming request (a little more...) (OOO)',
            ]
        ),
        (
            "tests/log1_61_log_lines.txt",
            [
                '2023-07-14 08:02:50.000 | INFO   Processing incoming request'
            ]
        ),
        (
            "tests/log1_ooo_unique_timestamp.txt",
            [
                '2023-07-14 08:00:01.000 | WARN   Connection lost due to timeout',
                '2023-07-14 08:00:03.000 | WARN   Insufficient disk space available (OOO)',
                '2023-07-14 08:00:04.000 | ERROR  Request processed unsuccessfully',
            ]
        ),
        (
            "tests/log1_ooo_duplicate_timestamp.txt",
            [
                '2023-07-14 08:02:33.000 | INFO   Request received from IP: 192.168.0.1',
                '                        | DEBUG  Performing database backup',
            ]
        ),
        (
            "tests/log1_ooo_duplicate_timestamp_multiline.txt",
            [
                '2023-07-14 08:02:33.000 | INFO   Request received from IP: 192.168.0.1',
                '                        | DEBUG  Performing database backup',
                '                        |  Backing up 50000 records...',
                '                        |  Backup complete',
            ]
        ),
        (
            "tests/log1_ooo_duplicate_timestamp_multiline2.txt",
            [
                '2023-07-14 08:02:33.000 | INFO   Request received from IP: 192.168.0.1',
                '                        | DEBUG  Performing database backup',
                '                        |  Backing up 50000 records...',
                '                        |  Backup complete',
                '                        | INFO   Data synchronization completed',
            ]
        ),
        (
            "tests/log9.jsonl",
            [
                '2023-07-14 08:00:01.000 | level: WARN',
                '                        | message: Connection lost due to timeout',
                '2023-07-14 08:00:04.000 | level: CRITICAL',
                '                        | message: Request processed unsuccessfully',
                '                        | stacktrace: Something went wrong',
                '                        | Traceback (last line is latest):',
                '                        |     sample.py: line 32',
                '                        |         divide(100, 0)',
                '                        |     sample.py: line 8',
                '                        |         return a / b',
                '                        | ZeroDivisionError: division by zero',
                '2023-07-14 08:00:06.000 | level: INFO',
                '                        | message: User authentication failed',
                '                        |   level: INFO',
                '                        | message: User authentication failed (again)',
            ]
        ),
        (
            "",
            [
            ]
        ),
    ]
)
def test_line_ooo_and_dedup(log_file: str, expected_lines):
    _run_merging_test(log_file, expected_lines)


@pytest.mark.parametrize(
    "log_file,expected_lines",
    [
        (
            "tests/log1_10_log_lines_with_multiline.txt",
            [
                '2023-07-14 08:00:11.000 | INFO   Processing incoming request',
                '                        | INFO   Processing incoming request (a little more...)',
                '                        | INFO   Processing incoming request (a little more...) (OOO)',
            ]
        ),
        (
            "tests/log1_ooo_duplicate_timestamp.txt",
            [
                '2023-07-14 08:00:11.000 | INFO   Processing incoming request',
                '                        | INFO   Processing incoming request (a little more...)',
            ]
        ),
        (
            "tests/log1_ooo_duplicate_timestamp.txt",
            [
                '2023-07-14 08:02:33.000 | INFO   Request received from IP: 192.168.0.1',
                '                        | DEBUG  Performing database backup',
            ]
        ),
    ]
)
def test_drop_non_timestamped_lines(log_file, expected_lines):
    _run_merging_test(log_file, expected_lines, ignore_non_timestamped=True)


def test_windowed_sort_does_not_truncate_after_initial_duplicates():
    items = [(1, ["a"]), (2, ["b"]), (1, ["c"]), (3, ["d"]), (4, ["e"]), (5, ["f"])]
    assert list(WindowedSort(3, items, key=itemgetter(0))) == [
        (1, ["a", "c"]),
        (2, ["b"]),
        (3, ["d"]),
        (4, ["e"]),
        (5, ["f"]),
    ]


def test_windowed_sort_maintains_lookahead_window_across_duplicates():
    items = [
        (1, ["a"]),
        (2, ["b"]),
        (3, ["c"]),
        (2, ["d"]),
        (3, ["e"]),
        (3, ["f"]),
        (5, ["g"]),
        (4, ["h"]),
    ]
    assert list(WindowedSort(3, items, key=itemgetter(0))) == [
        (1, ["a"]),
        (2, ["b", "d"]),
        (3, ["c", "e", "f"]),
        (4, ["h"]),
        (5, ["g"]),
    ]


def test_multiline_collapser_preserves_lines_after_early_duplicate_timestamp():
    base = datetime(2023, 7, 14, 8, 0, 0)
    log_seq = [(base + timedelta(seconds=i), f"msg {i}") for i in range(44)]
    # Insert a duplicate timestamp out-of-order inside the initial 40-item window
    log_seq.insert(5, (base, "msg 0 dup"))

    collapsed = list(MultilineLogCollapser()(log_seq))
    assert len(collapsed) == 44
    assert collapsed[0] == (base, "msg 0\nmsg 0 dup")
    assert collapsed[-1] == (base + timedelta(seconds=43), "msg 43")

