"""Read-only YouTube sign-in and the views/insights fetcher.

This sign-in is separate from the uploader's: it can read the channel and its
analytics but cannot upload or change anything. Its token is stored encrypted
next to the uploader's as stats_token.dpapi.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from src import auth
from src.config import Channel
from src.studio.store import Analytics, StudioStore, YouTubeVideo, now_text

log = logging.getLogger(__name__)

SCOPES = ("https://www.googleapis.com/auth/youtube.readonly",
          "https://www.googleapis.com/auth/yt-analytics.readonly")
TOKEN_FILE = "stats_token.dpapi"
FULL_METRICS = ("views,engagedViews,averageViewDuration,averageViewPercentage,"
                "likes,shares,comments,subscribersGained")
BASIC_METRICS = ("views,averageViewDuration,averageViewPercentage,"
                 "likes,shares,comments,subscribersGained")


class StatsError(Exception):
    pass


class StatsSignInNeeded(StatsError):
    pass


def _store(channel: Channel) -> auth.TokenStore:
    return auth.TokenStore(channel.paths.credentials / TOKEN_FILE)


def _client(channel: Channel) -> dict:
    return auth.client_config(channel.paths.credentials, channel.paths.shared_credentials)


def is_signed_in(channel: Channel) -> bool:
    return (channel.paths.credentials / TOKEN_FILE).is_file()


def sign_in(channel: Channel, timeout: int = 600) -> None:
    """Browser sign-in with read-only permissions; checks it is the right channel."""
    client = _client(channel)
    flow = InstalledAppFlow.from_client_config({"installed": client}, scopes=list(SCOPES))
    credentials = flow.run_local_server(
        host="localhost", port=0, open_browser=True, timeout_seconds=timeout,
        success_message="Signed in for Shorts Studio insights. You can close this tab.",
        access_type="offline", prompt="consent")
    if not credentials.refresh_token:
        raise StatsError("Google sent no refresh token; sign in again.")
    granted = set(credentials.granted_scopes or credentials.scopes or [])
    if not set(SCOPES) <= granted:
        raise StatsError("Both read permissions are needed. Sign in again and tick both.")
    youtube = build("youtube", "v3", credentials=credentials, cache_discovery=False)
    found = youtube.channels().list(part="id,snippet", mine=True).execute().get("items", [])
    if channel.channel_id and (not found or found[0]["id"] != channel.channel_id):
        title = found[0]["snippet"]["title"] if found else "no channel"
        raise StatsError(f"That sign-in is for {title}, not {channel.name}. "
                         "Sign in again and pick the right channel.")
    _store(channel).save({
        "version": 1, "client_id": client["client_id"],
        "refresh_token": credentials.refresh_token, "scopes": list(SCOPES),
        "authorized_at": now_text()})


def credentials_for(channel: Channel) -> Credentials:
    if not is_signed_in(channel):
        raise StatsSignInNeeded(f"{channel.name}: sign in for insights first.")
    try:
        record = _store(channel).load()
    except auth.AuthError as error:
        raise StatsSignInNeeded(f"{channel.name}: {error}") from None
    client = _client(channel)
    credentials = Credentials(None, refresh_token=record["refresh_token"],
                              token_uri=client["token_uri"], client_id=client["client_id"],
                              client_secret=client["client_secret"], scopes=list(SCOPES))
    try:
        credentials.refresh(Request())
    except RefreshError:
        raise StatsSignInNeeded(f"{channel.name}: Google no longer accepts the insights "
                                "sign-in. Sign in again.") from None
    except TransportError:
        raise StatsError("Could not reach Google.") from None
    return credentials


def parse_duration(text: str) -> int:
    """ISO 8601 duration such as PT1M5S -> seconds."""
    match = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", text or "")
    if not match:
        return 0
    days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def _chunks(items: list[str], size: int) -> Iterable[list[str]]:
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _number(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def upload_ids(youtube, channel: Channel) -> list[str]:
    mine = youtube.channels().list(part="id,contentDetails", mine=True).execute()
    items = mine.get("items", [])
    if not items:
        raise StatsError(f"{channel.name}: the signed-in account has no channel.")
    if channel.channel_id and items[0]["id"] != channel.channel_id:
        raise StatsSignInNeeded(f"{channel.name}: the insights sign-in is for another "
                                "channel. Sign in again.")
    playlist = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    ids, token = [], None
    while True:
        page = youtube.playlistItems().list(part="contentDetails", playlistId=playlist,
                                            maxResults=50, pageToken=token).execute()
        ids += [item["contentDetails"]["videoId"] for item in page.get("items", [])]
        token = page.get("nextPageToken")
        if not token:
            return ids


def refresh_videos(youtube, store: StudioStore, channel: Channel, taken_at: str) -> list[YouTubeVideo]:
    """Every upload of the channel with its current public counts."""
    saved = []
    for batch in _chunks(upload_ids(youtube, channel), 50):
        answer = youtube.videos().list(part="snippet,statistics,status,contentDetails",
                                       id=",".join(batch), maxResults=50).execute()
        for item in answer.get("items", []):
            status, stats = item.get("status", {}), item.get("statistics", {})
            video = YouTubeVideo(
                youtube_id=item["id"], channel=channel.name,
                title=item.get("snippet", {}).get("title", ""),
                published_at=item.get("snippet", {}).get("publishedAt", ""),
                privacy=status.get("privacyStatus", ""),
                publish_at=status.get("publishAt", "") or "",
                duration_s=parse_duration(item.get("contentDetails", {}).get("duration", "")),
                updated_at=taken_at)
            store.save_youtube_video(video)
            store.add_stats(video.youtube_id, taken_at, _number(stats.get("viewCount")),
                            _number(stats.get("likeCount")), _number(stats.get("commentCount")))
            saved.append(video)
    return saved


def refresh_analytics(analytics, store: StudioStore, videos: list[YouTubeVideo],
                      today: date) -> int:
    """Lifetime analytics per public video (YouTube Analytics lags 1-2 days)."""
    public = [video for video in videos if video.privacy == "public" and video.published_at]
    if not public:
        return 0
    start = min(video.published_at[:10] for video in public)
    end = today.isoformat()
    count = 0
    for batch in _chunks([video.youtube_id for video in public], 200):
        rows, names = _query(analytics, start, end, batch)
        for row in rows:
            values = dict(zip(names, row))
            store.save_analytics(Analytics(
                youtube_id=values["video"], until_date=end,
                views=_number(values.get("views")),
                engaged_views=_number(values.get("engagedViews")),
                avg_view_s=values.get("averageViewDuration"),
                avg_view_pct=values.get("averageViewPercentage"),
                likes=_number(values.get("likes")), shares=_number(values.get("shares")),
                comments=_number(values.get("comments")),
                subs_gained=_number(values.get("subscribersGained")),
                updated_at=now_text()))
            count += 1
    return count


def _query(analytics, start: str, end: str, ids: list[str]):
    last_error = None
    for metrics in (FULL_METRICS, BASIC_METRICS):
        try:
            answer = analytics.reports().query(
                ids="channel==MINE", startDate=start, endDate=end, metrics=metrics,
                dimensions="video", filters="video==" + ",".join(ids),
                maxResults=200, sort="-views").execute()
        except HttpError as error:
            last_error = error
            status = getattr(error.resp, "status", 0)
            if status == 403:
                raise StatsError("YouTube Analytics refused the request. Turn on the "
                                 "'YouTube Analytics API' in Google Cloud Console "
                                 "(APIs & Services > Library), then refresh.") from None
            continue  # engagedViews may not be accepted; try without it
        names = [header["name"] for header in answer.get("columnHeaders", [])]
        return answer.get("rows", []) or [], names
    raise StatsError(f"YouTube Analytics failed: {last_error}")


def refresh_channel(store: StudioStore, channel: Channel, now: datetime | None = None,
                    with_analytics: bool = True) -> str:
    """Refresh one channel. Returns a one-line summary for the app."""
    now = now or datetime.now(timezone.utc)
    credentials = credentials_for(channel)
    youtube = build("youtube", "v3", credentials=credentials, cache_discovery=False)
    videos = refresh_videos(youtube, store, channel, now_text(now))
    text = f"{channel.name}: {len(videos)} videos updated"
    if with_analytics:
        analytics = build("youtubeAnalytics", "v2", credentials=credentials,
                          cache_discovery=False)
        try:
            count = refresh_analytics(analytics, store, videos, now.date())
            text += f", analytics for {count}"
        except StatsError as error:
            text += f" (analytics: {error})"
    return text


def first_days(history: list[tuple[str, int | None]], published_at: str,
               days: int = 7) -> list[tuple[float, int]]:
    """(hours since publish, views) points within the first `days` days."""
    if not published_at:
        return []
    start = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
    limit = timedelta(days=days)
    points = []
    for taken_at, views in history:
        if views is None:
            continue
        moment = datetime.fromisoformat(taken_at.replace("Z", "+00:00"))
        if timedelta(0) <= moment - start <= limit:
            points.append(((moment - start).total_seconds() / 3600, views))
    return points
