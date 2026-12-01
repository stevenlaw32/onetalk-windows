import io

import onetalk.logging_setup as logging_setup
from onetalk.logging_setup import TimestampedTee


def test_timestamped_tee_prefixes_each_line():
    console = io.StringIO()
    file_stream = io.StringIO()
    tee = TimestampedTee(console, file_stream)

    tee.write("first\nsecond")
    tee.write(" half\n")

    assert console.getvalue() == "first\nsecond half\n"
    logged = file_stream.getvalue().splitlines()
    assert logged[0].endswith(" first")
    assert logged[1].endswith(" second half")


def test_timestamped_tee_accepts_bytes_from_hidden_console_wrappers():
    console = io.StringIO()
    file_stream = io.StringIO()
    tee = TimestampedTee(console, file_stream)

    tee.write("启动\n".encode("utf-8"))

    assert console.getvalue() == "启动\n"
    assert file_stream.getvalue().endswith(" 启动\n")


def test_pause_and_resume_native_fault_logging(monkeypatch):
    calls = []
    enabled = [True]
    stream = io.StringIO()

    monkeypatch.setattr(logging_setup, "_fault_stream", stream)
    monkeypatch.setattr(logging_setup.faulthandler, "is_enabled", lambda: enabled[0])

    def disable():
        calls.append(("disable", None))
        enabled[0] = False

    def enable(target):
        calls.append(("enable", target))
        enabled[0] = True

    monkeypatch.setattr(logging_setup.faulthandler, "disable", disable)
    monkeypatch.setattr(logging_setup.faulthandler, "enable", enable)

    logging_setup.pause_native_fault_logging()
    logging_setup.resume_native_fault_logging()

    assert calls == [("disable", None), ("enable", stream)]
