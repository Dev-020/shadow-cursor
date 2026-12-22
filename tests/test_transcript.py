"""
Turn records written by TranscriptRecorder (backlog #032): what one JSONL line holds, that the
capture moves to the archive first, and that no failure on either escapes to the turn.
Pure Python, no Qt and no CLI. The prompt bar's end-to-end recording lives in
tests/test_prompt_bar_transcript.py.
Run: python -m pytest tests/test_transcript.py
"""

import json
import os
import sys
from dataclasses import replace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import src.transcript as transcript_module
from src.config import HISTORY_CONFIG
from src.pointing import ScreenCapture, parse_reply_tags
from src.transcript import TranscriptRecorder, TurnRecord, local_day
import pytest

NOW = 1_800_000_000.0
LATER = NOW + 2.5


def make_config(tmp_path, **overrides):
    return replace(HISTORY_CONFIG,
                   transcripts_dir=str(tmp_path / "transcripts"),
                   archive_dir=str(tmp_path / "archive"),
                   **overrides)


def make_capture(tmp_path, name="screen-1800000000000.jpg"):
    folder = tmp_path / "claude"
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_bytes(b"jpeg-bytes")
    return ScreenCapture(str(path), 1280, 800, 0, 0, 2560, 1600)


def make_record(tmp_path, **overrides):
    reply = "Click Save at the top. [POINT:612,88:Save]"
    parsed = parse_reply_tags(reply)
    fields = dict(
        engine="claude", model="claude-sonnet-5", effort="medium",
        prompt="where do I click to save?", outcome="answered", error=None,
        reply=reply, display_text=parsed.display_text, tags=parsed, coordinate_grid=None,
        overlay_commands=[{"action": "cursor", "x": 1224, "y": 176, "label": "Save", "duration": 3.0}],
        capture=make_capture(tmp_path), submitted_at=NOW, completed_at=LATER,
    )
    fields.update(overrides)
    return TurnRecord(**fields)


def read_lines(config):
    path = os.path.join(config.transcripts_dir, f"{local_day(NOW)}.jsonl")
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


@pytest.mark.medium
def test_a_record_holds_the_whole_turn(tmp_path):
    config = make_config(tmp_path)
    record = make_record(tmp_path)

    written = TranscriptRecorder(config).record(record)

    assert written == os.path.join(config.transcripts_dir, f"{local_day(NOW)}.jsonl")
    line, = read_lines(config)
    assert line["schema"] == 1
    assert len(line["id"]) == 32
    assert line["submitted_at"].startswith(local_day(NOW))
    assert line["submitted_at"][-6] in "+-"  # local time carries its UTC offset
    assert line["duration_sec"] == 2.5
    assert line["engine"] == "claude"
    assert line["model"] == "claude-sonnet-5"
    assert line["effort"] == "medium"
    assert line["outcome"] == "answered"
    assert line["error"] is None
    assert line["prompt"] == "where do I click to save?"
    assert line["reply"] == "Click Save at the top. [POINT:612,88:Save]"
    assert line["display_text"] == "Click Save at the top."
    assert line["tags"] == {"found_tag": True, "clear": False,
                            "point": {"x": 612, "y": 88, "label": "Save"},
                            "markers": [], "highlights": [], "notes": [],
                            "arrows": [], "paths": [], "caption": None,
                            "coordinate_grid": None}
    assert line["overlay_commands"][0]["x"] == 1224
    assert line["screenshot"]["image_width"] == 1280
    assert line["screenshot"]["monitor"] == {"left": 0, "top": 0, "width": 2560, "height": 1600}


@pytest.mark.medium
def test_the_screenshot_path_is_the_archived_one(tmp_path):
    config = make_config(tmp_path)
    record = make_record(tmp_path)
    working_path = record.capture.path

    TranscriptRecorder(config).record(record)

    line, = read_lines(config)
    assert line["screenshot"]["archived"] is True
    assert line["screenshot"]["path"] == os.path.join(config.archive_dir, local_day(NOW),
                                                      os.path.basename(working_path))
    assert os.path.isfile(line["screenshot"]["path"])
    assert not os.path.exists(working_path)


@pytest.mark.medium
def test_agy_coordinates_keep_their_grid(tmp_path):
    config = make_config(tmp_path)
    parsed = parse_reply_tags("There. [CLEAR][MARKER:700,250:One][HIGHLIGHT:10,20,30,40:Panel][CAPTION:Look up]")
    record = make_record(tmp_path, engine="agy", model="gemini-3.8-flash-medium", effort=None,
                         reply="There.", display_text=parsed.display_text, tags=parsed,
                         coordinate_grid=1000)

    TranscriptRecorder(config).record(record)

    line, = read_lines(config)
    assert line["effort"] is None
    assert line["tags"]["coordinate_grid"] == 1000
    assert line["tags"]["clear"] is True
    assert line["tags"]["markers"] == [{"x": 700, "y": 250, "label": "One"}]
    assert line["tags"]["highlights"] == [{"x": 10, "y": 20, "w": 30, "h": 40, "label": "Panel"}]
    assert line["tags"]["caption"] == "Look up"


@pytest.mark.medium
def test_a_turn_without_a_reply_or_a_screenshot_still_records(tmp_path):
    config = make_config(tmp_path)
    record = make_record(tmp_path, outcome="timeout", error="No answer after 180s. Restarted claude.",
                         reply="", display_text="", tags=None, overlay_commands=[], capture=None)

    TranscriptRecorder(config).record(record)

    line, = read_lines(config)
    assert line["outcome"] == "timeout"
    assert line["error"] == "No answer after 180s. Restarted claude."
    assert line["screenshot"] is None
    assert line["tags"]["found_tag"] is False


@pytest.mark.medium
def test_records_append_one_line_per_turn(tmp_path):
    config = make_config(tmp_path)
    recorder = TranscriptRecorder(config)

    recorder.record(make_record(tmp_path, prompt="first"))
    recorder.record(make_record(tmp_path, prompt="second", capture=None))

    assert [line["prompt"] for line in read_lines(config)] == ["first", "second"]


@pytest.mark.medium
def test_a_broken_transcript_folder_does_not_raise(tmp_path):
    config = make_config(tmp_path)
    blocked = tmp_path / "transcripts"
    blocked.write_text("a file where the folder should be", encoding="utf-8")
    record = make_record(tmp_path)

    assert TranscriptRecorder(config).record(record) is None
    # The capture was still archived, so the screenshot is not lost with the record
    assert record.screenshot_archived is True
    assert os.path.isfile(record.screenshot_path)


@pytest.mark.medium
def test_a_failing_write_does_not_raise(tmp_path, monkeypatch):
    config = make_config(tmp_path)

    def explode(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(transcript_module, "open", explode, raising=False)

    assert TranscriptRecorder(config).record(make_record(tmp_path)) is None


@pytest.mark.medium
def test_a_failing_archive_still_writes_the_record(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    record = make_record(tmp_path)
    working_path = record.capture.path
    monkeypatch.setattr(transcript_module, "archive_capture",
                        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("access denied")))

    assert TranscriptRecorder(config).record(record) is None  # the whole record call is guarded

    monkeypatch.undo()
    monkeypatch.setattr(transcript_module.os, "replace",
                        lambda *args: (_ for _ in ()).throw(OSError("access denied")))
    monkeypatch.setattr(transcript_module.shutil, "move",
                        lambda *args: (_ for _ in ()).throw(OSError("access denied")))
    record = make_record(tmp_path, prompt="second try")

    TranscriptRecorder(config).record(record)

    line, = read_lines(config)
    assert line["screenshot"]["archived"] is False
    assert line["screenshot"]["path"] == working_path  # still on disk where it was taken
    assert os.path.isfile(working_path)


@pytest.mark.medium
def test_recording_can_be_turned_off_without_losing_captures(tmp_path):
    config = make_config(tmp_path, record_transcript=False)
    record = make_record(tmp_path)

    assert TranscriptRecorder(config).record(record) is None
    assert not os.path.exists(config.transcripts_dir)
    assert record.screenshot_archived is True and os.path.isfile(record.screenshot_path)


@pytest.mark.medium
def test_read_daily_transcript_success(tmp_path):
    config = make_config(tmp_path)
    recorder = TranscriptRecorder(config)
    r1 = make_record(tmp_path, prompt="prompt 1", reply="reply 1")
    r2 = make_record(tmp_path, prompt="prompt 2", reply="reply 2")
    recorder.record(r1)
    recorder.record(r2)

    records = transcript_module.read_daily_transcript(
        date_str=local_day(NOW),
        transcripts_dir=config.transcripts_dir
    )
    assert len(records) == 2
    assert records[0]["prompt"] == "prompt 1"
    assert records[1]["prompt"] == "prompt 2"


@pytest.mark.medium
def test_read_daily_transcript_missing_file(tmp_path):
    records = transcript_module.read_daily_transcript(
        date_str="2099-01-01",
        transcripts_dir=str(tmp_path / "nonexistent")
    )
    assert records == []


@pytest.mark.medium
def test_read_daily_transcript_corrupted_line(tmp_path):
    trans_dir = tmp_path / "transcripts"
    trans_dir.mkdir(parents=True, exist_ok=True)
    file_path = trans_dir / "2026-09-20.jsonl"
    file_path.write_text(
        '{"prompt": "valid 1", "display_text": "answer 1"}\n'
        'THIS IS NOT JSON\n'
        '{"prompt": "valid 2", "display_text": "answer 2"}\n',
        encoding="utf-8"
    )

    records = transcript_module.read_daily_transcript(
        date_str="2026-09-20",
        transcripts_dir=str(trans_dir)
    )
    assert len(records) == 2
    assert records[0]["prompt"] == "valid 1"
    assert records[1]["prompt"] == "valid 2"


@pytest.mark.medium
def test_with_store_records_to_store_and_writes_no_daily_file(tmp_path):
    import types
    from src import conversation_store as store

    config = make_config(tmp_path)
    record = make_record(tmp_path)
    working_path = record.capture.path
    cs = store.ConversationStore(config, runs_root=tmp_path / "runs")
    try:
        cs.start()
        ctx = types.SimpleNamespace(
            prompt=record.prompt, generation=1, surface="capsule"
        )
        returned = TranscriptRecorder(config, store=cs).record(record, ctx)
        assert returned == record.id
        assert cs.flush() is True

        # No daily JSONL file is written when a store is given.
        assert not os.path.exists(
            os.path.join(config.transcripts_dir, f"{local_day(NOW)}.jsonl")
        )

        # Capture is still archived to archive_dir before enqueuing.
        expected_archived = os.path.join(
            config.archive_dir, local_day(NOW), os.path.basename(working_path)
        )
        assert record.screenshot_archived is True
        assert record.screenshot_path == expected_archived
        assert os.path.isfile(expected_archived)
        assert not os.path.exists(working_path)

        # The same fields checked by the file tests are stored in the conversation store.
        stored_turns = store.frontline_turns(local_day(NOW), runs_root=tmp_path / "runs")
        assert len(stored_turns) == 1
        line = stored_turns[0]
        assert line["schema"] == 1
        assert line["id"] == record.id
        assert line["submitted_at"].startswith(local_day(NOW))
        assert line["submitted_at"][-6] in "+-"
        assert line["duration_sec"] == 2.5
        assert line["engine"] == "claude"
        assert line["model"] == "claude-sonnet-5"
        assert line["effort"] == "medium"
        assert line["outcome"] == "answered"
        assert line["error"] is None
        assert line["prompt"] == "where do I click to save?"
        assert line["reply"] == "Click Save at the top. [POINT:612,88:Save]"
        assert line["display_text"] == "Click Save at the top."
        assert line["tags"] == {
            "found_tag": True,
            "clear": False,
            "point": {"x": 612, "y": 88, "label": "Save"},
            "markers": [],
            "highlights": [],
            "notes": [],
            "arrows": [],
            "paths": [],
            "caption": None,
            "coordinate_grid": None,
        }
        assert line["overlay_commands"][0]["x"] == 1224
        assert line["screenshot"]["archived"] is True
        assert line["screenshot"]["path"] == expected_archived
        assert line["screenshot"]["image_width"] == 1280
        assert line["screenshot"]["monitor"] == {
            "left": 0,
            "top": 0,
            "width": 2560,
            "height": 1600,
        }

        [ex] = store.exchanges(role="frontline", runs_root=tmp_path / "runs")
        assert ex.exchange_id == record.id
        assert ex.prompt is not None
        assert ex.prompt.surface == "capsule"
        assert ex.prompt.screenshot_path == expected_archived
        assert ex.entries[0].kind == "reply"
        assert ex.entries[0].form == "short"
        assert ex.entries[0].shown_on == "card"
    finally:
        cs.stop()


@pytest.mark.medium
def test_with_store_and_recording_off_archives_capture_and_writes_nothing(tmp_path):
    from src import conversation_store as store

    config = make_config(tmp_path, record_transcript=False)
    record = make_record(tmp_path)
    cs = store.ConversationStore(config, runs_root=tmp_path / "runs")
    try:
        cs.start()
        assert TranscriptRecorder(config, store=cs).record(record) is None
        assert cs.flush(timeout=60.0) is True  # the writer's SQLite open can pass the 5 s default on a busy disk
        assert not os.path.exists(config.transcripts_dir)
        assert record.screenshot_archived is True and os.path.isfile(record.screenshot_path)
        assert store.exchanges(role="frontline", runs_root=tmp_path / "runs") == []
    finally:
        cs.stop()



# ---- notes, colours and lifetimes (#082 P2) ---------------------------------------------------------

def test_tags_json_adds_notes_and_optional_colour_and_lifetime_keys():
    from src.transcript import tags_json
    tags = parse_reply_tags('Done. [MARKER:1,2:a] [MARKER at=3,4 label="b" color=red for=30] '
                            '[HIGHLIGHT box=5,6,7,8 color=#12ab34] [NOTE at=9,10 text="n" for=5 style=plate]')
    stored = tags_json(tags, 1000)
    assert stored["markers"] == [{"x": 1, "y": 2, "label": "a"},
                                 {"x": 3, "y": 4, "label": "b", "color": "red", "for": 30}]
    assert stored["highlights"] == [{"x": 5, "y": 6, "w": 7, "h": 8, "label": "", "color": "#12ab34"}]
    assert stored["notes"] == [{"x": 9, "y": 10, "text": "n", "color": None, "style": "plate", "for": 5}]
    assert stored["coordinate_grid"] == 1000
    # every key older readers know is still there, with the same meaning
    assert {"found_tag", "clear", "point", "markers", "highlights", "caption", "coordinate_grid"} <= set(stored)


def test_old_records_and_hand_built_tags_still_work():
    from src.conversation import _describe_overlay_command
    from src.pointing import ReplyTags
    from src.transcript import tags_json
    # tags built without the new fields (as older code or tests do) still store, with no extra keys
    bare = ReplyTags(display_text="x", markers=[(1, 2, "a")], highlights=[(1, 2, 3, 4, "h")], found_tag=True)
    stored = tags_json(bare, None)
    assert stored["markers"] == [{"x": 1, "y": 2, "label": "a"}]
    assert stored["highlights"] == [{"x": 1, "y": 2, "w": 3, "h": 4, "label": "h"}]
    assert stored["notes"] == []
    assert tags_json(None, None)["notes"] == []
    # the thread reads stored commands of both generations
    assert _describe_overlay_command({"action": "cursors", "markers": [{}, {}]}) == "2 marker(s)"
    assert _describe_overlay_command({"action": "highlight", "regions": [{}]}) == "1 highlight(s)"
    assert _describe_overlay_command({"action": "shapes", "shapes": [{}, {}, {}]}) == "3 shape(s)"
    assert _describe_overlay_command({"action": "shapes"}) == "0 shape(s)"


def test_a_caption_lifetime_is_recorded_only_when_given():
    from src.transcript import tags_json
    given = tags_json(parse_reply_tags('Done. [CAPTION text="Go" for=40]'), None)
    assert given["caption"] == "Go" and given["caption_for"] == 40
    plain = tags_json(parse_reply_tags("Done. [CAPTION:Go]"), None)
    assert "caption_for" not in plain


# ---- arrows and paths (#068 P3 fix round F1) ---------------------------------------------------------

def test_tags_json_adds_arrows_and_paths_with_optional_styles():
    from src.pointing import ReplyTags
    from src.transcript import tags_json
    # both kinds with and without style
    tags = parse_reply_tags('Done. [ARROW from=1,2 to=3,4 label="a"] '
                            '[ARROW from=5,6 to=7,8 color=red for=15] '
                            '[PATH points=10,20;30,40 label="p"] '
                            '[PATH points=50,60;70,80;90,100 color=#aabbcc for=25]')
    stored = tags_json(tags, 1000)
    assert stored["arrows"] == [
        {"from": [1, 2], "to": [3, 4], "label": "a"},
        {"from": [5, 6], "to": [7, 8], "label": "", "color": "red", "for": 15},
    ]
    assert stored["paths"] == [
        {"points": [[10, 20], [30, 40]], "label": "p"},
        {"points": [[50, 60], [70, 80], [90, 100]], "label": "", "color": "#aabbcc", "for": 25},
    ]
    assert isinstance(stored["paths"][0]["points"][0], list)  # points must be lists, not tuples
    assert {"arrows", "paths"} <= set(stored)

    # reply without them stores []
    empty = tags_json(parse_reply_tags("No drawings here."), None)
    assert empty["arrows"] == []
    assert empty["paths"] == []

    # tags_json(None, None) stores []
    none_stored = tags_json(None, None)
    assert none_stored["arrows"] == []
    assert none_stored["paths"] == []

    # hand-built ReplyTags with no arrow_styles/path_styles still stores (as _styles pads)
    hand_built = ReplyTags(display_text="test", arrows=[(1, 2, 3, 4, "arr")], paths=[(((1, 2), (3, 4)), "pth")])
    hb_stored = tags_json(hand_built, None)
    assert hb_stored["arrows"] == [{"from": [1, 2], "to": [3, 4], "label": "arr"}]
    assert hb_stored["paths"] == [{"points": [[1, 2], [3, 4]], "label": "pth"}]


def test_log_once_is_thread_safe_across_real_threads(capsys, monkeypatch):
    import threading
    import uuid

    monkeypatch.setattr(transcript_module, "_logged_failures", set())
    n_threads = 12
    shared_msgs = [f"shared-{uuid.uuid4().hex}-{i}" for i in range(25)]
    barrier = threading.Barrier(n_threads)
    errors = []

    def worker(tid: int):
        try:
            barrier.wait(timeout=5.0)
            for msg in shared_msgs:
                transcript_module.log_once(msg)
            transcript_module.log_once(f"unique-{tid}-{uuid.uuid4().hex}")
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
        assert not t.is_alive()

    assert errors == []
    out_lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    expected_count = len(shared_msgs) + n_threads
    assert len(out_lines) == expected_count
    assert len(set(out_lines)) == expected_count
    assert len(transcript_module._logged_failures) == expected_count
