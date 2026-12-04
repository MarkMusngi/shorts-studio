"""Shorts Studio: approval gate, store, agent runner, pipeline glue, stats."""

import json
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from src import config, files
from src.database import Database, Status
from src.studio import pipeline, runner, stats
from src.studio import settings as studio_settings
from src.studio.store import (BUILDING, REVIEW, STOPPED, WRITING, Analytics, StudioStore,
                              YouTubeVideo)
from src.watcher import APPROVAL_NEEDED, Intake
from tests.helpers import MANILA, drop, make_channel, make_home, mp4

NOW = datetime(2026, 12, 3, 9, 0, tzinfo=MANILA)


def plain_db(paths):
    return Database(paths.database, encrypt=lambda b: b, decrypt=lambda b: b)


def settle(intake, channel, start=NOW):
    """Scan until files count as settled (they must stop changing first)."""
    moment = start
    for _ in range(3):
        intake.scan(channel, moment)
        moment += timedelta(seconds=channel.settings.file_stable_seconds + 1)
    return moment


# ----------------------------------------------------------------- settings ---
def test_require_approval_defaults_off_and_channel_can_turn_it_on(tmp_path):
    paths = make_home(tmp_path)
    assert config.load_settings(paths.settings).require_approval is False
    channel = make_channel(paths, require_approval=True)
    assert channel.settings.require_approval is True


def test_require_approval_must_be_true_or_false(tmp_path):
    paths = make_home(tmp_path)
    with pytest.raises(config.ConfigError, match="require_approval"):
        make_channel(paths, require_approval="yes")


# ------------------------------------------------------------ approval gate ---
def test_unapproved_video_is_held_and_approved_one_is_queued(tmp_path):
    paths = make_home(tmp_path)
    channel = make_channel(paths, require_approval=True)
    video = drop(channel, "story")
    with plain_db(paths) as db:
        intake = Intake(db, in_use=lambda _p: False)
        moment = settle(intake, channel)
        row = db.videos(channel.name)[0]
        assert row.status is Status.DETECTED and row.last_error == APPROVAL_NEEDED

        db.approve(channel.name, files.sha256(video), video.name, moment)
        settle(intake, channel, moment)
        assert db.videos(channel.name)[0].status is Status.QUEUED


def test_changing_the_file_after_approval_holds_it_again(tmp_path):
    paths = make_home(tmp_path)
    channel = make_channel(paths, require_approval=True)
    video = drop(channel, "story")
    with plain_db(paths) as db:
        intake = Intake(db, in_use=lambda _p: False)
        db.approve(channel.name, files.sha256(video), video.name, NOW)
        moment = settle(intake, channel)
        assert db.videos(channel.name)[0].status is Status.QUEUED
        video.write_bytes(mp4("a different cut"))
        settle(intake, channel, moment + timedelta(minutes=5))
        row = db.videos(channel.name)[0]
        assert row.status is Status.DETECTED and row.last_error == APPROVAL_NEEDED


def test_channels_without_the_gate_are_unchanged(tmp_path):
    paths = make_home(tmp_path)
    channel = make_channel(paths)
    drop(channel, "story")
    with plain_db(paths) as db:
        settle(Intake(db, in_use=lambda _p: False), channel)
        assert db.videos(channel.name)[0].status is Status.QUEUED


# -------------------------------------------------------------------- store ---
def test_projects_notes_and_recovery(tmp_path):
    with StudioStore(tmp_path / "studio.db") as store:
        project = store.add_project("cartoons", "Rain rule", "it rains up")
        store.update_project(project.id, stage=BUILDING, cost_usd=1.5)
        assert store.recover_interrupted() == 1
        assert store.project(project.id).stage == STOPPED
        with pytest.raises(ValueError):
            store.update_project(project.id, stage="flying")
        with pytest.raises(ValueError):
            store.update_project(project.id, nonsense=1)
        store.save_note("general", "hooks first")
        store.save_note("general", "hooks first!")
        assert store.note("general") == "hooks first!"
        assert store.note_keys() == ["general"]


def test_stats_latest_and_history(tmp_path):
    with StudioStore(tmp_path / "studio.db") as store:
        store.save_youtube_video(YouTubeVideo("abc", "cartoons", "T", "2026-12-01T05:05:00Z",
                                              "public", "", 25, "x"))
        store.add_stats("abc", "2026-12-01T06:00:00+00:00", 10, 1, 0)
        store.add_stats("abc", "2026-12-01T09:00:00+00:00", 90, 4, 2)
        assert store.latest_stats()["abc"][:3] == (90, 4, 2)
        assert [views for _, views in store.stats_history("abc")] == [10, 90]
        store.save_analytics(Analytics("abc", "2026-12-03", 80, 50, 20.5, 81.0, 4, 1, 2, 3, "x"))
        assert store.analytics()["abc"].engaged_views == 50


# ------------------------------------------------------------------- runner ---
def test_parse_line_turns_the_stream_into_steps():
    assert runner.parse_line('{"type":"system","subtype":"init","session_id":"s1"}')[0] \
        .session_id == "s1"
    events = runner.parse_line(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Rendering round 2"},
        {"type": "tool_use", "name": "Bash", "input": {"command": "node render_bb.mjs six"}}]}}))
    assert [e.kind for e in events] == ["text", "tool"]
    assert events[1].text == "$ node render_bb.mjs six"
    result = runner.parse_line('{"type":"result","result":"done","total_cost_usd":1.25}')[0]
    assert (result.kind, result.cost_usd, result.failed) == ("result", 1.25, False)
    over = runner.parse_line('{"type":"result","subtype":"error_max_budget_usd","is_error":true}')
    assert over[0].failed and "budget" in over[0].text
    assert runner.parse_line("not json")[0].kind == "log"
    assert runner.parse_line('{"type":"system","subtype":"hook_started"}') == []


def test_sign_in_failure_is_explained():
    line = json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Failed to authenticate: OAuth session expired"}]}})
    event = runner.parse_line(line)[0]
    assert event.kind == "error" and "/login" in event.text


def test_build_command_new_and_resumed():
    new = runner.build_command("claude", "id1", False, 15, "")
    assert new[new.index("--session-id") + 1] == "id1" and "--resume" not in new
    assert new[new.index("--max-budget-usd") + 1] == "15"
    assert new[new.index("--permission-mode") + 1] == "dontAsk"
    again = runner.build_command("claude", "id1", True, 7.5, "opus")
    assert again[again.index("--resume") + 1] == "id1"
    assert again[again.index("--model") + 1] == "opus"


def test_claude_run_streams_events_from_a_fake_claude(tmp_path):
    fake = tmp_path / "fake_claude.py"
    fake.write_text(
        "import sys, json\n"
        "prompt = sys.stdin.read()\n"
        "print(json.dumps({'type':'system','subtype':'init','session_id':'abc'}))\n"
        "print(json.dumps({'type':'assistant','message':{'content':[{'type':'text','text':'got '+str(len(prompt))}]}}))\n"
        "print(json.dumps({'type':'result','result':'ok','total_cost_usd':0.5}))\n",
        encoding="utf-8")
    run = runner.ClaudeRun([sys.executable, str(fake)], tmp_path, "hello", tmp_path / "log.jsonl")
    run.start()
    deadline = time.monotonic() + 20
    while not run.finished and time.monotonic() < deadline:
        time.sleep(0.05)
    events = []
    while not run.events.empty():
        events.append(run.events.get())
    assert [e.kind for e in events] == ["session", "text", "result"]
    assert events[1].text == "got 5" and events[2].cost_usd == 0.5
    assert (tmp_path / "log.jsonl").read_text(encoding="utf-8").count("\n") == 3


def test_a_run_that_dies_still_reports_an_end(tmp_path):
    run = runner.ClaudeRun([sys.executable, "-c", "print('boom')"], tmp_path, "",
                           tmp_path / "log.jsonl")
    run.start()
    deadline = time.monotonic() + 20
    while not run.finished and time.monotonic() < deadline:
        time.sleep(0.05)
    kinds = []
    while not run.events.empty():
        kinds.append(run.events.get())
    assert kinds[-1].kind == "result" and kinds[-1].failed


# ----------------------------------------------------------------- pipeline ---
def test_new_project_folder_takes_the_next_number(tmp_path):
    (tmp_path / "scripts" / "18_sixseven").mkdir(parents=True)
    (tmp_path / "scripts" / "02_noon").mkdir()
    folder = pipeline.new_project_folder(tmp_path, "In This Town, It Rains Upward")
    assert folder == "scripts/19_it_rains_upward"
    assert (tmp_path / folder).is_dir()


def test_messages_carry_the_prompt_idea_and_gate(tmp_path):
    with StudioStore(tmp_path / "s.db") as store:
        project = store.add_project("cartoons", "Rain", "it rains up")
        project = store.update_project(project.id, folder="scripts/19_rain")
    gated = pipeline.first_message("STANDARD", project, "keep it short", True)
    assert gated.startswith("STANDARD") and "it rains up" in gated
    assert "Stage 1 only" in gated and "keep it short" in gated
    assert "straight through" in pipeline.first_message("S", project, "", False)
    assert "funnier" in pipeline.script_approved_message("funnier")
    assert "slower" in pipeline.changes_message("slower")


def _manifest(pipe: Path, folder: str, **data):
    (pipe / folder).mkdir(parents=True, exist_ok=True)
    (pipe / folder / "studio.json").write_text(json.dumps(data), encoding="utf-8")


def test_read_manifest_resolves_files_and_reports_missing_ones(tmp_path):
    with StudioStore(tmp_path / "s.db") as store:
        project = store.update_project(store.add_project("b", "R", "i").id,
                                       folder="scripts/19_rain")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "rain_v5.mp4").write_bytes(mp4("rain"))
    _manifest(tmp_path, project.folder, stage="review", title="Rain", tags=["a", 3],
              final_video="out/rain_v5.mp4", thumbnail="brand/missing.jpg",
              versions=[{"round": 1, "video": "out/rain_v1.mp4"}])
    manifest = pipeline.read_manifest(tmp_path, project)
    assert manifest.stage == "review" and manifest.tags == ("a",)
    assert manifest.final_video.name == "rain_v5.mp4" and manifest.thumbnail is None
    assert manifest.problems == ("thumbnail not found: brand/missing.jpg",)


def test_default_publish_time_is_far_enough_ahead(tmp_path):
    channel = make_channel(make_home(tmp_path))
    when = pipeline.default_publish_time(channel, "13:05", NOW)
    assert (when.hour, when.minute) == (13, 5) and when.date() == NOW.date()
    late = pipeline.default_publish_time(channel, "13:05", NOW.replace(hour=12, minute=30))
    assert late.date() == NOW.date() + timedelta(days=1)


def test_approve_video_hands_over_exactly_the_approved_file(tmp_path):
    paths = make_home(tmp_path / "home")
    channel = make_channel(paths, require_approval=True)
    source = tmp_path / "rain_v5.mp4"
    source.write_bytes(mp4("rain"))
    thumb = tmp_path / "thumb.jpg"
    thumb.write_bytes(b"\xff\xd8\xff\xe0 made-up image")
    publish = NOW + timedelta(days=1)
    with plain_db(paths) as db:
        name = pipeline.approve_video(db, channel, source, thumb, "Rain", "desc #shorts",
                                      ("animation",), publish, NOW)
        assert name == "rain_v5.mp4"
        assert db.is_approved(channel.name, files.sha256(source))
        data = json.loads((channel.paths.metadata / "rain_v5.json").read_text(encoding="utf-8"))
        assert data["privacy_status"] == "private" and data["thumbnail"] == "rain_v5.jpg"
        assert datetime.fromisoformat(data["scheduled_publish_time"]) == publish
        assert not list(channel.paths.videos.glob("*.part"))
        settle(Intake(db, in_use=lambda _p: False), channel)
        assert db.videos(channel.name)[0].status is Status.QUEUED

        with pytest.raises(pipeline.ApprovalError, match="already waiting"):
            pipeline.approve_video(db, channel, source, thumb, "Rain", "", (), publish, NOW)
        with pytest.raises(pipeline.ApprovalError, match="too soon"):
            pipeline.approve_video(db, channel, source, None, "Rain", "", (),
                                   NOW + timedelta(minutes=5), NOW)


def test_studio_settings_are_created_and_validated(tmp_path):
    paths = make_home(tmp_path)
    settings = studio_settings.load(paths)
    assert settings.script_gate and settings.agent == "claude" and settings.pipelines == {}
    with pytest.raises(ValueError, match="No video pipeline"):
        studio_settings.pipeline_dir(paths, settings, "nope")
    studio_settings.settings_path(paths).write_text('{"pipelines": {}, "bogus": 1}')
    with pytest.raises(ValueError, match="bogus"):
        studio_settings.load(paths)
    studio_settings.settings_path(paths).write_text('{"agent": "nobody"}')
    with pytest.raises(ValueError, match="no agent named 'nobody'"):
        studio_settings.load(paths)


def test_old_claude_settings_are_moved_into_agents(tmp_path):
    paths = make_home(tmp_path)
    studio_settings.settings_path(paths).write_text(json.dumps({
        "pipelines": {"cartoons": "../cartoon-pipeline"}, "claude_command": "claude2",
        "model": "opus", "max_budget_usd": 7.5}))
    settings = studio_settings.load(paths)
    assert settings.agents["claude"] == {"command": "claude2", "model": "opus",
                                         "max_budget_usd": 7.5}
    agent = studio_settings.agent_for(settings, "cartoons")
    assert (agent.name, agent.config.max_budget_usd, agent.config.model) == ("claude", 7.5, "opus")
    saved = json.loads(studio_settings.settings_path(paths).read_text())
    assert "claude_command" not in saved and saved["pipelines"] == {"cartoons": "../cartoon-pipeline"}
    assert studio_settings.pipeline_dir(paths, settings, "cartoons").name == "cartoon-pipeline"


def test_agent_choice_project_then_channel_then_default(tmp_path):
    settings = studio_settings.StudioSettings(agent="codex", channel_agents={"chess": "gemini"})
    assert studio_settings.agent_name(settings, "other") == "codex"
    assert studio_settings.agent_name(settings, "chess") == "gemini"
    assert studio_settings.agent_name(settings, "chess", "claude") == "claude"
    assert studio_settings.agent_name(settings, "chess", "removed-agent") == "gemini"


def test_channel_prompt_is_added_to_the_standard_prompt(tmp_path):
    paths = make_home(tmp_path)
    (paths.home / "config").mkdir(exist_ok=True)
    (paths.home / "config" / "base.md").write_text("STANDARD", encoding="utf-8")
    (paths.home / "config" / "chess.md").write_text("CHESS NOTES", encoding="utf-8")
    settings = studio_settings.StudioSettings(prompt_file="config/base.md",
                                              channel_prompts={"chess": "config/chess.md"})
    assert studio_settings.full_prompt(paths, settings, "chess") == "STANDARD\n\nCHESS NOTES"
    assert studio_settings.full_prompt(paths, settings, "other") == "STANDARD"


# -------------------------------------------------------------------- stats ---
def test_parse_duration():
    assert stats.parse_duration("PT1M5S") == 65
    assert stats.parse_duration("PT45S") == 45
    assert stats.parse_duration("P1DT1H") == 90000
    assert stats.parse_duration("") == 0


class _Call:
    def __init__(self, answer):
        self.answer = answer

    def execute(self):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class FakeYouTube:
    def __init__(self, channel_id):
        self.channel_id = channel_id

    def channels(self):
        return self

    def playlistItems(self):
        return self

    def videos(self):
        return self

    def list(self, **kw):
        if "mine" in kw:
            return _Call({"items": [{"id": self.channel_id, "contentDetails": {
                "relatedPlaylists": {"uploads": "UU1"}}}]})
        if "playlistId" in kw:
            if kw.get("pageToken") is None:
                return _Call({"items": [{"contentDetails": {"videoId": "v1"}}],
                              "nextPageToken": "p2"})
            return _Call({"items": [{"contentDetails": {"videoId": "v2"}}]})
        return _Call({"items": [
            {"id": "v1", "snippet": {"title": "One", "publishedAt": "2026-12-01T05:05:00Z"},
             "status": {"privacyStatus": "public"}, "contentDetails": {"duration": "PT25S"},
             "statistics": {"viewCount": "1200", "likeCount": "30", "commentCount": "4"}},
            {"id": "v2", "snippet": {"title": "Two", "publishedAt": "2026-12-02T01:00:00Z"},
             "status": {"privacyStatus": "private", "publishAt": "2026-12-03T05:05:00Z"},
             "contentDetails": {"duration": "PT40S"}, "statistics": {}}]})


def test_refresh_videos_reads_every_page_and_stores_counts(tmp_path):
    channel = make_channel(make_home(tmp_path / "h"))
    with StudioStore(tmp_path / "s.db") as store:
        saved = stats.refresh_videos(FakeYouTube(channel.channel_id), store, channel,
                                     "2026-12-03T00:00:00+00:00")
        assert [v.youtube_id for v in saved] == ["v1", "v2"]
        assert store.latest_stats()["v1"][:3] == (1200, 30, 4)
        assert store.latest_stats()["v2"][0] is None
        assert {v.youtube_id: v.duration_s for v in store.youtube_videos()} == {"v1": 25, "v2": 40}


def test_wrong_channel_sign_in_is_refused(tmp_path):
    channel = make_channel(make_home(tmp_path / "h"))
    with StudioStore(tmp_path / "s.db") as store, pytest.raises(stats.StatsSignInNeeded):
        stats.refresh_videos(FakeYouTube("UCzzzzzzzzzzzzzzzzzzzzzz"), store, channel, "x")


class FakeAnalytics:
    def __init__(self, reject_engaged=False):
        self.reject_engaged = reject_engaged
        self.calls = []

    def reports(self):
        return self

    def query(self, **kw):
        self.calls.append(kw)
        if self.reject_engaged and "engagedViews" in kw["metrics"]:
            from googleapiclient.errors import HttpError

            class Resp(dict):
                status = 400
                reason = "bad"
            return _Call(HttpError(Resp(), b"{}"))
        names = kw["metrics"].split(",")
        values = {"views": 1000, "engagedViews": 700, "averageViewDuration": 18,
                  "averageViewPercentage": 72.5, "likes": 30, "shares": 2,
                  "comments": 4, "subscribersGained": 3}
        return _Call({"columnHeaders": [{"name": "video"}] + [{"name": n} for n in names],
                      "rows": [["v1"] + [values[n] for n in names]]})


@pytest.mark.parametrize("reject", [False, True])
def test_refresh_analytics_saves_public_videos_only(tmp_path, reject):
    videos = [YouTubeVideo("v1", "b", "One", "2026-12-01T05:05:00Z", "public", "", 25, "x"),
              YouTubeVideo("v2", "b", "Two", "2026-12-02T01:00:00Z", "private", "", 40, "x")]
    fake = FakeAnalytics(reject_engaged=reject)
    with StudioStore(tmp_path / "s.db") as store:
        assert stats.refresh_analytics(fake, store, videos, date(2026, 12, 3)) == 1
        saved = store.analytics()["v1"]
    assert fake.calls[0]["filters"] == "video==v1"
    assert fake.calls[0]["startDate"] == "2026-12-01"
    assert saved.views == 1000 and saved.avg_view_pct == 72.5
    assert saved.engaged_views == (None if reject else 700)


def test_first_days_keeps_only_the_first_week():
    history = [("2026-12-01T04:00:00+00:00", 1), ("2026-12-01T07:05:00+00:00", 50),
               ("2026-12-05T05:05:00+00:00", 400), ("2026-12-20T05:05:00+00:00", 900)]
    points = stats.first_days(history, "2026-12-01T05:05:00Z")
    assert points == [(2.0, 50), (96.0, 400)]
