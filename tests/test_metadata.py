import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from src import config
from src.config import ChannelPaths, load_settings
from src.metadata import MetadataError, load_package

NOW = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
MANILA = timezone(timedelta(hours=8))
JPEG = b"\xff\xd8\xff\xe0 made-up image"
PNG = b"\x89PNG\r\n\x1a\n made-up image"
SETTINGS = load_settings(config.CODE_ROOT / "config" / "settings.json")
EXAMPLE = json.loads(
    (config.CODE_ROOT / "config" / "metadata.example.json").read_text(encoding="utf-8"))


@pytest.fixture
def paths(tmp_path):
    paths = ChannelPaths(tmp_path, "stories")
    paths.create_directories()
    (paths.videos / "story.mp4").write_bytes(b"video")
    (paths.thumbnails / "example.jpg").write_bytes(JPEG)
    return paths


def write(paths, content=None, without=(), **changes):
    if content is None:
        data = {**EXAMPLE, **changes}
        for name in without:
            del data[name]
        content = json.dumps(data)
    (paths.metadata / "story.json").write_text(content, encoding="utf-8")


def load(paths, now=NOW, settings=SETTINGS):
    return load_package(paths.videos / "story.mp4", paths, settings, now)


def problems(paths):
    with pytest.raises(MetadataError) as caught:
        load(paths)
    return caught.value


# --- accepted files --------------------------------------------------------

def test_the_example_file_is_accepted(paths):
    write(paths)
    package = load(paths)
    request = package.request
    assert request.video == paths.videos / "story.mp4"
    assert request.title == "Example AI Animation"
    assert request.description == "An original animated story."
    assert request.tags == ("animation", "AI animation", "cartoon")
    assert request.category_id == "1"
    assert request.privacy_status == "private"
    assert request.publish_at == datetime(2026, 12, 5, 12, 0, tzinfo=MANILA)
    assert request.made_for_kids is False
    assert request.contains_synthetic_media is True
    assert package.thumbnail == paths.thumbnails / "example.jpg"
    assert package.metadata_file == paths.metadata / "story.json"


def test_only_the_required_fields_are_needed(paths):
    write(paths, json.dumps({"title": "A", "privacy_status": "unlisted",
                             "made_for_kids": True,
                             "contains_synthetic_media": False}))
    package = load(paths)
    assert package.thumbnail is None
    assert package.request.publish_at is None
    assert package.request.tags == ()
    assert package.request.category_id == "1"


@pytest.mark.parametrize("value", [
    "2026-12-05T12:00:00", "2026-12-05T12:00", "2026-12-05 12:00",
    "2026-12-05T12:00:00+08:00", "2026-12-05T04:00:00Z", "2026-12-04T23:00:00-05:00",
])
def test_times_without_a_zone_are_manila_and_zones_are_respected(paths, value):
    write(paths, scheduled_publish_time=value)
    assert load(paths).request.publish_at == datetime(2026, 12, 5, 12, 0, tzinfo=MANILA)


def test_null_means_not_scheduled_and_no_thumbnail(paths):
    write(paths, scheduled_publish_time=None, thumbnail=None, privacy_status="public")
    package = load(paths)
    assert package.request.publish_at is None and package.thumbnail is None


def test_png_thumbnail_and_upper_case_names_are_accepted(paths):
    (paths.thumbnails / "Cover.PNG").write_bytes(PNG)
    write(paths, thumbnail="Cover.PNG")
    assert load(paths).thumbnail.name == "Cover.PNG"


def test_file_saved_with_a_bom_is_accepted(paths):
    (paths.metadata / "story.json").write_text(json.dumps(EXAMPLE), encoding="utf-8-sig")
    assert load(paths).request.title == EXAMPLE["title"]


def test_non_english_text_is_kept(paths):
    write(paths, title="Ang kuwento ♞ 棋", description="Señor ♛")
    assert load(paths).request.title == "Ang kuwento ♞ 棋"


@pytest.mark.parametrize("changes", [
    {"title": "x" * 100},
    {"description": "é" * 2500},          # exactly 5000 bytes
    {"tags": ["x" * 500]},
    {"tags": ["x" * 249, "y" * 250]},     # 499 characters and one comma
    {"tags": ["a " + "x" * 496]},         # 498 characters and two quotes
])
def test_text_exactly_at_the_limit_is_accepted(paths, changes):
    write(paths, **changes)
    load(paths)


# --- refused files ---------------------------------------------------------

@pytest.mark.parametrize("name", [
    "title", "privacy_status", "made_for_kids", "contains_synthetic_media",
])
def test_each_required_field_is_enforced(paths, name):
    write(paths, without=[name])
    assert problems(paths).problems == (f"missing field: {name}",)


@pytest.mark.parametrize("changes, expected", [
    ({"title": ""}, "title"),
    ({"title": "   "}, "title"),
    ({"title": 5}, "title"),
    ({"title": "x" * 101}, "limit is 100"),
    ({"title": "a <b>"}, "< or >"),
    ({"title": "two\nlines"}, "single line"),
    ({"title": "bad \ud800"}, "broken character"),
    ({"description": None}, "description"),
    ({"description": "é" * 2501}, "5002 bytes"),
    ({"description": "->"}, "< or >"),
    ({"tags": "animation"}, "tags"),
    ({"tags": ["ok", ""]}, "tags"),
    ({"tags": ["ok", 3]}, "tags"),
    ({"tags": ["<x>"]}, "< or >"),
    ({"tags": ["x" * 501]}, "501 characters"),
    ({"tags": ["x" * 250, "y" * 250]}, "501 characters"),
    ({"tags": ["a " + "x" * 497]}, "501 characters"),
    ({"category_id": 1}, "category_id"),
    ({"category_id": "film"}, "category_id"),
    ({"category_id": "0"}, "category_id"),
    ({"privacy_status": "hidden"}, "privacy_status"),
    ({"privacy_status": None}, "privacy_status"),
    ({"made_for_kids": "false"}, "made_for_kids"),
    ({"made_for_kids": 0}, "made_for_kids"),
    ({"contains_synthetic_media": None}, "contains_synthetic_media"),
    ({"scheduled_publish_time": ""}, "date and time"),
    ({"scheduled_publish_time": "2026-12-05"}, "date and time"),
    ({"scheduled_publish_time": "05/12/2026 12:00"}, "date and time"),
    ({"scheduled_publish_time": 1790000000}, "date and time"),
    ({"scheduled_publish_time": "2026-02-30T12:00:00"}, "not a real date"),
    ({"scheduled_publish_time": "2026-12-05T25:00:00"}, "not a real date"),
    ({"scheduled_publish_time": "2026-11-30T12:00:00+08:00"}, "in the past"),
    ({"scheduled_publish_time": "2026-12-01T08:59:00+08:00"}, "less than 60 minutes"),
    ({"privacy_status": "public"}, 'needs privacy_status "private"'),
    ({"schedule_publish_time": "2026-12-05T12:00"}, "unknown field"),
    ({"thumbnail": "../secret.jpg"}, "file name inside"),
    ({"thumbnail": "C:\\pictures\\a.jpg"}, "file name inside"),
    ({"thumbnail": "sub/a.jpg"}, "file name inside"),
    ({"thumbnail": ""}, "file name inside"),
    ({"thumbnail": 4}, "file name inside"),
    ({"thumbnail": "a.gif"}, ".jpg, .jpeg or .png"),
])
def test_invalid_values_are_refused(paths, changes, expected):
    write(paths, **changes)
    error = problems(paths)
    assert expected in str(error)
    assert not error.only_missing_files


def test_publication_just_far_enough_away_is_accepted(paths):
    write(paths, scheduled_publish_time="2026-12-01T09:00:00+08:00")
    load(paths)


def test_lead_time_follows_the_settings(paths):
    write(paths, scheduled_publish_time="2026-12-01T09:00:00+08:00")
    with pytest.raises(MetadataError, match="120 minutes"):
        load(paths, settings=replace(SETTINGS, min_publish_lead_minutes=120))


def test_all_problems_are_reported_together(paths):
    write(paths, title="", privacy_status="x", made_for_kids="no", extra=1)
    assert len(problems(paths).problems) == 4


@pytest.mark.parametrize("content, expected", [
    ("", "not valid JSON"),
    ('{"title": "A",}', "line 1"),
    ("[1]", "one JSON object"),
    ('{"title": "A", "title": "B"}', "given twice: title"),
])
def test_broken_json_is_refused(paths, content, expected):
    write(paths, content)
    assert expected in str(problems(paths))


def test_file_in_another_encoding_is_refused(paths):
    (paths.metadata / "story.json").write_bytes(
        '{"title": "Señor"}'.encode("cp1252"))
    assert "UTF-8" in str(problems(paths))


@pytest.mark.parametrize("content, name", [
    (b"", "example.jpg"), (PNG, "example.jpg"), (JPEG, "example.png"),
    (b"<html>", "example.jpg"),
])
def test_wrong_image_content_is_refused(paths, content, name):
    (paths.thumbnails / name).write_bytes(content)
    write(paths, thumbnail=name)
    assert "not a real" in str(problems(paths))


def test_oversized_thumbnail_is_refused(paths):
    with (paths.thumbnails / "example.jpg").open("r+b") as file:
        file.seek(50 * 1024 * 1024)
        file.write(b"x")
    write(paths)
    assert "larger than 50 MB" in str(problems(paths))


def test_thumbnail_that_is_a_folder_is_refused(paths):
    (paths.thumbnails / "folder.jpg").mkdir()
    write(paths, thumbnail="folder.jpg")
    assert "cannot read" in str(problems(paths))


# --- files that have not arrived -------------------------------------------

def test_missing_metadata_can_be_waited_for(paths):
    error = problems(paths)
    assert error.only_missing_files
    assert "story.json" in str(error)


def test_missing_thumbnail_blocks_the_upload_but_can_be_waited_for(paths):
    write(paths, thumbnail="later.jpg")
    error = problems(paths)
    assert error.only_missing_files
    assert "later.jpg" in str(error)


def test_missing_thumbnail_with_other_mistakes_is_not_just_waiting(paths):
    write(paths, thumbnail="later.jpg", title="")
    error = problems(paths)
    assert not error.only_missing_files and len(error.problems) == 2


@pytest.mark.parametrize("content", [None, b""])
def test_missing_or_empty_video_is_refused(paths, content):
    video = paths.videos / "story.mp4"
    video.unlink()
    if content is not None:
        video.write_bytes(content)
    write(paths)
    assert "story.mp4" in str(problems(paths))
    assert not problems(paths).only_missing_files


def test_other_file_types_are_refused(paths):
    other = paths.videos / "story.mov"
    other.write_bytes(b"video")
    write(paths)
    with pytest.raises(MetadataError, match=".mp4"):
        load_package(other, paths, SETTINGS, NOW)
