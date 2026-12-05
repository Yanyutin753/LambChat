from datetime import datetime, timezone

from src.infra.chat.user_message_timestamp import format_user_message_with_timestamp


def test_format_user_message_with_timestamp_uses_user_timezone() -> None:
    formatted = format_user_message_with_timestamp(
        "hello",
        user_timezone="Asia/Shanghai",
        now=datetime(2026, 4, 28, 12, 34, 56, tzinfo=timezone.utc),
    )

    assert formatted == ("[User message sent at: 2026-04-28 20:34:56 +08:00 Asia/Shanghai] hello")


def test_format_user_message_with_timestamp_falls_back_to_utc() -> None:
    formatted = format_user_message_with_timestamp(
        "hello",
        user_timezone="Mars/Olympus",
        now=datetime(2026, 4, 28, 12, 34, 56, tzinfo=timezone.utc),
    )

    assert formatted == "[User message sent at: 2026-04-28 12:34:56 +00:00 UTC] hello"


def test_scheduled_clock_follows_stable_task_and_changes_between_runs():
    from src.infra.chat.user_message_timestamp import format_scheduled_message_with_timestamp

    task = "Report discrepancies in the attached shipment manifest."
    first, second = (
        format_scheduled_message_with_timestamp(
            task, "UTC", datetime(2026, 12, day, tzinfo=timezone.utc)
        )
        for day in (1, 2)
    )
    assert first.startswith(task)
    assert first != second
    assert first.split("2026-12-01")[0] == second.split("2026-12-02")[0]


def test_scheduled_clock_identifies_the_run_start_separately_from_times_in_task():
    from src.infra.chat.user_message_timestamp import format_scheduled_message_with_timestamp

    message = format_scheduled_message_with_timestamp(
        "An earlier run started at 01:05.",
        "Asia/Shanghai",
        datetime(2026, 12, 1, 1, 36, tzinfo=timezone.utc),
    )
    assert message.startswith("An earlier run started at 01:05.")
    assert "run start = 2026-12-01 09:36:00 +08:00 Asia/Shanghai" in message


def test_scheduled_time_only_requests_bind_the_current_time_inside_the_instruction():
    from src.infra.chat.user_message_timestamp import format_scheduled_message_with_timestamp

    now = datetime(2026, 12, 5, 17, 9, tzinfo=timezone.utc)
    for request, bound in (
        (
            "An older run started at 01:05. Output only this run start time as HH:MM.",
            "this run start time (01:09)",
        ),
        (
            "Return the start time of this run in HH:MM format.",
            "the start time of this run (01:09)",
        ),
        ("上次运行于 23:42 启动。请只返回本次启动时间，格式为 HH:MM。", "本次启动时间（01:09）"),
    ):
        rendered = format_scheduled_message_with_timestamp(request, "Asia/Shanghai", now)
        assert bound in rendered.split("\n\n", 1)[0]
        assert "2026-12-06 01:09:00 +08:00 Asia/Shanghai" in rendered


def test_scheduled_clock_preserves_quoted_composite_and_other_timezone_requests():
    from src.infra.chat.user_message_timestamp import format_scheduled_message_with_timestamp

    for task in (
        'Translate "Return this run start time as HH:MM."',
        "If approval fails, return this run start time as HH:MM.",
        "Compare both runs. Return this run start time as HH:MM.",
        "Return this run start time as HH:MM in UTC.",
        "After a wait, return the current time in HH:MM.",
        "请解释“请只返回本次启动时间，格式为 HH:MM。”",
    ):
        assert format_scheduled_message_with_timestamp(task, "Asia/Shanghai").startswith(
            task + "\n\n"
        )
