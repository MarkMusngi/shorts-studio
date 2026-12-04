"""Shorts Studio: what the Videos and Insights tabs show (no window needed)."""

from src.database import Status, Video
from src.studio import theme, views
from src.studio.store import Analytics, Project, YouTubeVideo
from src.studio.widgets import step_of


def yt(ident, privacy="public", publish_at="", published="2026-12-01T05:05:00Z", title=None):
    return YouTubeVideo(ident, "cartoons", title or f"Video {ident}", published, privacy,
                        publish_at, 30, "x")


def upload(ident, status, youtube_id=None, filename=None):
    values = dict.fromkeys(Video.__dataclass_fields__)
    values.update(id=ident, channel="cartoons", filename=filename or f"v{ident}.mp4",
                  folder="", file_hash="h", file_size=1, mtime_ns=1, status=status,
                  detected_at="x", updated_at="x", title=f"Upload {ident}", youtube_id=youtube_id,
                  retry_count=0, network_retries=0, needs_check=0, session_final=0,
                  thumbnail_status="", thumbnail_retries=0)
    return Video(**values)


def project(ident, stage, youtube_id="", approved_file=""):
    return Project(ident, "cartoons", f"Project {ident}", "idea", "scripts/x", stage, "", 0.0,
                   "", youtube_id, approved_file, "", "x", "x")


def test_rows_merge_youtube_uploader_and_projects_without_duplicates():
    rows = views.build_rows(
        [yt("A"), yt("B", "private", publish_at="2026-12-09T05:05:00Z")],
        [upload(1, Status.QUEUED), upload(2, Status.UPLOADED, youtube_id="A", filename="a.mp4")],
        [project(7, "waiting for approval"), project(8, "approved", approved_file="a.mp4")],
        {"A": (1200, 30, 1, "t")})
    by_title = {row.title: row for row in rows}
    assert len(rows) == 4  # A (YouTube, linked to project 8), B, upload 1, project 7
    assert by_title["Video A"].group == views.PUBLIC and by_title["Video A"].views == 1200
    assert by_title["Video A"].project_id == 8
    assert by_title["Video B"].group == views.SCHEDULED
    assert by_title["Upload 1"].stage == "Waiting to upload"
    assert by_title["Project 7"].group == views.NEEDS
    assert rows[0].title == "Project 7"  # things that need you come first


def test_filters_and_summary():
    rows = views.build_rows([yt("A", title="Rain falls up"), yt("B", title="Lost glasses")],
                            [], [project(3, "script ready")],
                            {"A": (100, 1, 0, "t"), "B": (50, 0, 0, "t")})
    assert [r.title for r in rows if views.matches(r, "rain", "All channels", None)] == ["Rain falls up"]
    assert all(views.matches(r, "", "cartoons", None) for r in rows)
    assert not any(views.matches(r, "", "chess-clips", None) for r in rows)
    assert [r.title for r in rows if views.matches(r, "", "", views.NEEDS)] == ["Project 3"]
    assert views.summary(rows) == {"needs": 1, "progress": 0, "scheduled": 0, "public": 2,
                                   "views": 150}


def test_insight_summary_weights_percent_by_views():
    videos = [yt("A"), yt("B"), yt("C", "private")]
    latest = {"A": (900, 0, 0, "t"), "B": (100, 0, 0, "t"), "C": (0, 0, 0, "t")}
    analytics = {"A": Analytics("A", "d", 900, 400, 20, 80.0, 0, 0, 0, 5, "x"),
                 "B": Analytics("B", "d", 100, 50, 10, 40.0, 0, 0, 0, 1, "x")}
    info = views.insight_summary(videos, latest, analytics)
    assert (info.total_views, info.best_title, info.public_count) == (1000, "Video A", 2)
    assert info.median_views == 500
    assert round(info.avg_view_pct, 1) == 76.0
    assert info.subs_gained == 6
    empty = views.insight_summary([], {}, {})
    assert empty.median_views is None and empty.avg_view_pct is None


def test_axis_and_number_helpers():
    assert views.nice_top(29735) == 50000
    assert views.nice_top(1800) == 2000
    assert views.nice_top(0) == 1
    assert views.short_number(29735) == "29.7K"
    assert views.short_number(3000) == "3K"
    assert views.short_number(1_250_000) == "1.2M"
    assert views.short_number(512) == "512"


def test_title_from_idea_uses_the_first_sentence_on_word_boundaries():
    assert views.title_from_idea("In this town rain falls up. Grandpa keeps") == \
        "In this town rain falls up"
    long = "In this town, the old lighthouse keeper is a myth, but is actually real and he plays drums"
    title = views.title_from_idea(long)
    assert title.endswith("…") and len(title) <= 71 and not title[:-1].endswith(" ")
    assert views.title_from_idea("   ") == "Untitled idea"


def test_stage_labels_and_steps():
    assert views.project_stage_label("waiting for approval") == "Video ready for you"
    assert views.project_stage_label("unknown thing") == "Unknown thing"
    assert step_of("script ready") == 1 and step_of("waiting for approval") == 3
    assert step_of("approved") == 4 and step_of("approved", public=True) == 5


def test_every_stage_colour_exists_in_both_palettes():
    for colour in set(theme.STAGE_COLOURS.values()):
        assert getattr(theme.LIGHT, colour) and getattr(theme.DARK, colour)
