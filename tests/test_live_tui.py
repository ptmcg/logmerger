import asyncio
from datetime import datetime

import littletable as lt
import pytest
from textual.widgets import DataTable

from logmerger.interactive_viewing import InteractiveLogMergeViewerApp
from logmerger.live_tailing import LiveTailFeed
from logmerger.live_tailing import LiveBatch, LiveLine, LiveRow


def make_live_app(log_file, *, inline=False, line_numbers=True):
    feed = LiveTailFeed(
        log_file,
        cutoff=datetime(2024, 1, 1),
        poll_interval=0.01,
        batch_interval=0.03,
    )
    app = InteractiveLogMergeViewerApp()
    app.config(
        log_file_names=[str(log_file)],
        display_width=100,
        show_line_numbers=line_numbers,
        merged_log_lines_table=lt.Table(),
        show_merged_logs_inline=inline,
        show_clock=False,
        live_feed=feed,
    )
    return app


async def wait_for_rows(pilot, app, count):
    for _ in range(100):
        if app.query_one(DataTable).row_count >= count:
            return
        await pilot.pause(0.02)
    worker = app._live_worker
    raise AssertionError(
        f"expected at least {count} rows; model={len(app.merged_log_lines_table)}, "
        f"worker_state={getattr(worker, 'state', None)}, worker_error={getattr(worker, 'error', None)}"
    )


async def wait_for_content(pilot, app, fragment):
    for _ in range(100):
        if any(fragment in getattr(row, app.log_file_names[0]) for row in app.merged_log_lines_table):
            return
        await pilot.pause(0.02)
    raise AssertionError(f"expected a live row containing {fragment!r}")


@pytest.mark.parametrize("inline", [False, True])
def test_live_rows_update_model_and_both_layouts_support_search_and_late_timestamps(tmp_path, inline):
    log_file = tmp_path / "app.log"
    log_file.write_text(
        "2024-01-01 00:00:00 first\n2024-01-03 00:00:00 third\n",
        encoding="utf-8",
    )
    app = make_live_app(log_file, inline=inline)

    async def scenario():
        async with app.run_test(size=(100, 30)) as pilot:
            await wait_for_rows(pilot, app, 2)
            display_table = app.query_one(DataTable)
            assert len(app.merged_log_lines_table) == 2
            assert not app.live_feed.follower._closed
            assert display_table.get_cell_at((0, 0)) == "1"

            with log_file.open("a", encoding="utf-8") as log:
                log.write("continued detail\n")
            await wait_for_content(pilot, app, "continued detail")
            updated_timestamp = "2024-01-03 00:00:00.000"
            updated_index = app._live_row_indexes[updated_timestamp]
            updated_key = app._live_row_keys[updated_timestamp]
            assert app._live_row_height(app.merged_log_lines_table[updated_index], updated_index) >= 2
            assert app._live_error is None, repr(app._live_error)
            assert display_table.get_row_height(updated_key) >= 2

            with log_file.open("a", encoding="utf-8") as log:
                log.write("2024-01-02 00:00:00 late arrival\n")
            await wait_for_rows(pilot, app, 3)
            app.move_cursor_to_timestamp("2024-01-02 00:00:00")
            assert display_table.cursor_row == 2

            app.current_search_string = "late arrival"
            app.move_cursor_to_line_number(0)
            await pilot.pause(0.05)
            app.move_to_next_search_line()
            assert display_table.cursor_row == 2

    asyncio.run(scenario())


def test_live_viewer_pauses_follow_when_user_moves_and_can_resume(tmp_path):
    log_file = tmp_path / "app.log"
    log_file.write_text(
        "2024-01-01 00:00:00 first\n2024-01-02 00:00:00 second\n",
        encoding="utf-8",
    )
    app = make_live_app(log_file, line_numbers=False)

    async def scenario():
        async with app.run_test(size=(100, 30)) as pilot:
            await wait_for_rows(pilot, app, 2)
            display_table = app.query_one(DataTable)
            display_table.move_cursor(row=0, animate=False)
            await pilot.pause(0.05)
            assert app.follow_bottom is False

            with log_file.open("a", encoding="utf-8") as log:
                log.write("2024-01-03 00:00:00 third\n")
            await wait_for_rows(pilot, app, 3)
            assert display_table.cursor_row == 0

            app.action_resume_follow()
            assert display_table.cursor_row == 2
            assert app.follow_bottom is True

    asyncio.run(scenario())


def test_live_viewer_info_handles_empty_file(tmp_path):
    log_file = tmp_path / "empty.log"
    log_file.touch()
    app = make_live_app(log_file, line_numbers=False)

    async def scenario():
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.05)
            assert len(app.merged_log_lines_table) == 0
            info = await app._compose_info_text()
            assert f"| {log_file} | 0 | - |" in info
            assert "| Overall (merged) | 0 | - |" in info

    asyncio.run(scenario())


def test_live_viewer_keeps_late_duplicate_timestamp_in_separate_row(tmp_path):
    log_file = tmp_path / "app.log"
    log_file.touch()
    app = make_live_app(log_file)

    async def scenario():
        async with app.run_test(size=(100, 30)) as pilot:
            timestamp = datetime(2024, 1, 1)
            app.add_live_batch(LiveBatch((LiveRow(timestamp, (LiveLine("first", False),)),)))
            app.add_live_batch(LiveBatch((LiveRow(timestamp, (LiveLine("second", False),)),)))
            assert len(app.merged_log_lines_table) == 2
            assert app.query_one(DataTable).get_cell_at((1, 0)) == "2"

    asyncio.run(scenario())


def test_live_viewer_applies_continuation_before_duplicate_in_same_batch(tmp_path):
    log_file = tmp_path / "app.log"
    log_file.touch()
    app = make_live_app(log_file)

    async def scenario():
        async with app.run_test(size=(100, 30)):
            timestamp = datetime(2024, 1, 1)
            app.add_live_batch(LiveBatch((LiveRow(timestamp, (LiveLine("first", False),)),)))
            app.add_live_batch(LiveBatch((LiveRow(timestamp, (
                LiveLine("detail", True), LiveLine("second", False),
            )),)))
            rows = list(app.merged_log_lines_table)
            assert len(rows) == 2
            assert getattr(rows[0], str(log_file)) == "first\ndetail"
            assert getattr(rows[1], str(log_file)) == "second"

    asyncio.run(scenario())