import io
import sys

from scheduler.cli import use_utf8_output


def test_report_symbols_survive_a_windows_code_page_stdout(monkeypatch):
    raw = io.BytesIO()
    cp1252_stdout = io.TextIOWrapper(raw, encoding="cp1252", newline="\n")
    monkeypatch.setattr(sys, "stdout", cp1252_stdout)

    use_utf8_output()
    print("   └─ Ada: max 19 hours/week")
    sys.stdout.flush()

    assert raw.getvalue().decode("utf-8") == "   └─ Ada: max 19 hours/week\n"
