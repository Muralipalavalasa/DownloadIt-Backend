"""Reliability tests for the download pipeline: format selection, size limits,
failure reporting, streaming, cleanup and concurrency. No test contacts a media site."""

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import anyio
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from yt_dlp.utils import DownloadError

import app.main as main_module
import app.services.job_queue as job_queue_module
import app.workers.download_worker as download_worker
from app.api.routes import downloads as downloads_route
from app.core.config import settings
from app.core.database import Base, get_db
from app.main import app
from app.models.download import Download
from app.models.user import User
from app.providers.base import MediaFormat, MediaMetadata, Platform
from app.providers.errors import (
    DownloadInterrupted,
    DownloadSizeExceeded,
    FFmpegUnavailable,
    MediaMergeFailed,
    ProviderAccessDenied,
    ProviderRateLimited,
    ProviderUnavailable,
)
from app.providers.registry import ProviderRegistry
from app.providers.ytdlp_provider import YtDlpProvider
from app.services.download_service import INTERRUPTED_DOWNLOAD_ERROR, fail_interrupted_jobs
from app.services.job_queue import InProcessDownloadJobQueue
from app.services.storage_service import LocalTemporaryStorage
from app.workers.download_worker import process_download_job
from tests.test_ytdlp_provider import VIDEO_INFO, YOUTUBE_URL, FakeYoutubeDL, provider, reset_fake_ytdlp  # noqa: F401

MIB = 1024 * 1024
SAMPLE_URL = 'https://samplelib.com/mp4/sample-5s.mp4'

CINEMASCOPE_INFO = {
    **VIDEO_INFO,
    'formats': [
        {'format_id': '401', 'ext': 'mp4', 'width': 3840, 'height': 1608, 'vcodec': 'av01', 'acodec': 'none'},
        {'format_id': '137', 'ext': 'mp4', 'width': 1920, 'height': 804, 'vcodec': 'avc1', 'acodec': 'none', 'filesize': 50 * MIB},
        {'format_id': '136', 'ext': 'mp4', 'width': 1280, 'height': 536, 'vcodec': 'avc1', 'acodec': 'none', 'filesize': 20 * MIB},
        {'format_id': '139', 'ext': 'm4a', 'vcodec': 'none', 'acodec': 'mp4a', 'abr': 48, 'filesize': 1 * MIB},
        {'format_id': '140', 'ext': 'm4a', 'vcodec': 'none', 'acodec': 'mp4a', 'abr': 129, 'filesize': 2 * MIB},
    ],
}


class MergingFakeYoutubeDL(FakeYoutubeDL):
    """Writes the merged .mp4 for video+audio selectors (the base fake writes .m4a)."""

    def extract_info(self, url: str, download: bool = False):
        if download and self.options.get('format', '').startswith('bestvideo'):
            self.options = {**self.options, 'format': self.options['format'].replace('[ext=m4a]', '')}
        return super().extract_info(url, download)


@pytest.fixture
def app_logs(caplog):
    # The 'app' logger does not propagate to the root logger, so attach caplog directly.
    app_logger = logging.getLogger('app')
    app_logger.addHandler(caplog.handler)
    caplog.set_level(logging.INFO, logger='app')
    try:
        yield caplog
    finally:
        app_logger.removeHandler(caplog.handler)


async def asgi_body_chunk_sizes(path: str, authorization: str) -> list[int]:
    scope = {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'http_version': '1.1',
        'method': 'GET',
        'scheme': 'http',
        'path': path,
        'raw_path': path.encode(),
        'query_string': b'',
        'root_path': '',
        'headers': [(b'host', b'testserver'), (b'authorization', authorization.encode())],
        'client': ('127.0.0.1', 50000),
        'server': ('testserver', 80),
    }
    sizes: list[int] = []
    request_sent = False

    async def receive():
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {'type': 'http.request', 'body': b'', 'more_body': False}
        await anyio.sleep_forever()

    async def send(message):
        if message['type'] == 'http.response.start':
            assert message['status'] == 200
        elif message['type'] == 'http.response.body' and message.get('body'):
            sizes.append(len(message['body']))

    await app(scope, receive, send)
    return sizes


def create_user(session, email: str = 'reliability@example.com') -> User:
    user = User(email=email)
    session.add(user)
    session.commit()
    return user


def create_job(session, user_id: UUID, **overrides) -> Download:
    values = {
        'user_id': user_id,
        'source_url': SAMPLE_URL,
        'platform': 'direct',
        'status': 'pending',
        'format': 'mp4',
        'quality': 'source',
    }
    values.update(overrides)
    job = Download(**values)
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


class ScriptedProvider:
    """Minimal direct provider whose download behaviour each test scripts."""

    platform = Platform.DIRECT
    display_name = 'Scripted provider'
    requires_authorization = False
    is_enabled = True

    def __init__(self, download=None, media_format: MediaFormat | None = None) -> None:
        self._download = download
        self.media_format = media_format or MediaFormat('mp4', 'source')

    def can_handle(self, url: str) -> bool:
        return url.startswith('https://samplelib.com/')

    def platform_for(self, _url: str) -> Platform:
        return Platform.DIRECT

    def validate_url(self, _url: str) -> None:
        return None

    def select_format(self, metadata: MediaMetadata, _output_format: str, _quality: str) -> MediaFormat:
        return metadata.available_formats[0]

    def analyze(self, _url: str) -> MediaMetadata:
        return MediaMetadata(
            title='Scripted video',
            duration=None,
            thumbnail=None,
            available_formats=(self.media_format,),
            content_type='video/mp4',
            extension='.mp4',
        )

    def download(self, url, destination: Path, media_format, progress_callback=None) -> None:
        if self._download is not None:
            self._download(destination, progress_callback)
        else:
            destination.write_bytes(b'scripted-mp4')


def run_job(session, storage, scripted: ScriptedProvider, **job_values) -> Download:
    user = create_user(session, f'{uuid4().hex}@example.com')
    job = create_job(session, user.id, **job_values)
    processed = process_download_job(session, job.id, registry=ProviderRegistry([scripted]), storage=storage)
    assert processed is not None
    return processed


# --- Format selection -------------------------------------------------------


def test_widescreen_streams_map_to_nominal_quality_buckets(monkeypatch) -> None:
    ytdlp = provider(monkeypatch)
    FakeYoutubeDL.info = CINEMASCOPE_INFO

    formats = {item.quality: item for item in ytdlp.analyze(YOUTUBE_URL).available_formats}

    assert formats['1080p'].resolution == '1920x804'
    assert formats['720p'].resolution == '1280x536'
    assert formats['1080p'].provider_data.selector == (
        'bestvideo[width=1920][height=804][ext=mp4]+bestaudio[ext=m4a]'
    )


def test_size_estimate_uses_best_audio_and_is_unknown_when_a_stream_size_is_missing(monkeypatch) -> None:
    ytdlp = provider(monkeypatch)
    FakeYoutubeDL.info = CINEMASCOPE_INFO

    formats = {item.quality: item for item in ytdlp.analyze(YOUTUBE_URL).available_formats}

    # 1080p video (50 MiB) + the highest-bitrate audio (2 MiB), not the first listed (1 MiB).
    assert formats['1080p'].filesize == 52 * MIB
    assert formats['audio'].filesize == 2 * MIB
    # The 4K stream reports no size: the estimate must be unknown, not just the audio size.
    assert formats['best'].resolution == '3840x1608'
    assert formats['best'].filesize is None
    assert formats['best'].requires_merge is True


def test_best_prefers_higher_merged_stream_over_low_combined_stream(monkeypatch) -> None:
    ytdlp = provider(monkeypatch)
    FakeYoutubeDL.info = {
        **VIDEO_INFO,
        'formats': [
            {'format_id': '18', 'ext': 'mp4', 'width': 640, 'height': 360, 'vcodec': 'avc1', 'acodec': 'mp4a', 'filesize': 5 * MIB},
            *CINEMASCOPE_INFO['formats'][1:],
        ],
    }

    best = ytdlp.select_format(ytdlp.analyze(YOUTUBE_URL), 'mp4', 'best')

    assert best.resolution == '1920x804'
    assert best.requires_merge is True


def test_best_uses_combined_stream_when_ffmpeg_is_missing(monkeypatch) -> None:
    ytdlp = provider(monkeypatch, ffmpeg_path=None)
    FakeYoutubeDL.info = {
        **VIDEO_INFO,
        'formats': [
            {'format_id': '18', 'ext': 'mp4', 'width': 640, 'height': 360, 'vcodec': 'avc1', 'acodec': 'mp4a', 'filesize': 5 * MIB},
            *CINEMASCOPE_INFO['formats'][1:],
        ],
    }

    metadata = ytdlp.analyze(YOUTUBE_URL)
    best = ytdlp.select_format(metadata, 'mp4', 'best')

    assert best.resolution == '640x360'
    assert best.requires_merge is False
    with pytest.raises(FFmpegUnavailable):
        ytdlp.select_format(metadata, 'mp4', '1080p')


def test_h264_is_preferred_and_pinned_when_codecs_share_a_resolution(monkeypatch) -> None:
    ytdlp = provider(monkeypatch)
    FakeYoutubeDL.info = {
        **VIDEO_INFO,
        'formats': [
            {'format_id': '399', 'ext': 'mp4', 'width': 1920, 'height': 804, 'vcodec': 'av01.0.08M.08', 'acodec': 'none', 'filesize': 14 * MIB},
            {'format_id': '137', 'ext': 'mp4', 'width': 1920, 'height': 804, 'vcodec': 'avc1.640028', 'acodec': 'none', 'filesize': 30 * MIB},
            CINEMASCOPE_INFO['formats'][4],
        ],
    }

    selected = ytdlp.select_format(ytdlp.analyze(YOUTUBE_URL), 'mp4', '1080p')

    assert selected.video_codec == 'avc1.640028'
    assert selected.filesize == 32 * MIB
    assert selected.provider_data.selector == (
        'bestvideo[width=1920][height=804][vcodec^=avc1][ext=mp4]+bestaudio[ext=m4a]'
    )


def test_best_skips_streams_over_the_size_limit(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'download_max_bytes', 30 * MIB)
    ytdlp = provider(monkeypatch)
    FakeYoutubeDL.info = {**CINEMASCOPE_INFO, 'formats': CINEMASCOPE_INFO['formats'][1:]}

    formats = {item.quality: item for item in ytdlp.analyze(YOUTUBE_URL).available_formats}

    assert '1080p' not in formats
    assert formats['best'].resolution == '1280x536'


# --- Provider download: size limits, progress, error mapping ----------------


def test_merged_download_enforces_limit_across_both_streams(monkeypatch, tmp_path) -> None:
    ytdlp = provider(monkeypatch)
    monkeypatch.setattr(YtDlpProvider, '_load_ytdlp', staticmethod(lambda: (MergingFakeYoutubeDL, DownloadError)))
    selected = ytdlp.select_format(ytdlp.analyze(YOUTUBE_URL), 'mp4', '1080p')
    destination = tmp_path / 'job' / 'generated.mp4'
    monkeypatch.setattr(settings, 'download_max_bytes', 100)
    # Each stream is under the limit on its own; together they exceed it.
    FakeYoutubeDL.progress_events = [
        {'status': 'downloading', 'downloaded_bytes': 60, 'total_bytes': 60},
        {'status': 'finished', 'downloaded_bytes': 60, 'total_bytes': 60},
        {'status': 'downloading', 'downloaded_bytes': 50, 'total_bytes': 50},
    ]

    with pytest.raises(DownloadSizeExceeded):
        ytdlp.download(YOUTUBE_URL, destination, selected, lambda _downloaded, _total: None)

    assert list(destination.parent.iterdir()) == []


def test_merged_download_reports_progress_against_combined_total(monkeypatch, tmp_path) -> None:
    ytdlp = provider(monkeypatch)
    monkeypatch.setattr(YtDlpProvider, '_load_ytdlp', staticmethod(lambda: (MergingFakeYoutubeDL, DownloadError)))
    selected = ytdlp.select_format(ytdlp.analyze(YOUTUBE_URL), 'mp4', '1080p')
    info_dict = {'requested_formats': [{'filesize': 600}, {'filesize_approx': 400}]}
    FakeYoutubeDL.progress_events = [
        {'status': 'downloading', 'downloaded_bytes': 300, 'total_bytes': 600, 'info_dict': info_dict},
        {'status': 'finished', 'downloaded_bytes': 600, 'total_bytes': 600, 'info_dict': info_dict},
        {'status': 'downloading', 'downloaded_bytes': 200, 'total_bytes': 400, 'info_dict': info_dict},
    ]
    progress: list[tuple[int, int | None]] = []

    ytdlp.download(YOUTUBE_URL, tmp_path / 'job' / 'generated.mp4', selected, lambda d, t: progress.append((d, t)))

    assert progress == [(300, 1000), (800, 1000)]


def test_stream_skipped_by_ytdlp_max_filesize_reports_size_limit(monkeypatch, tmp_path) -> None:
    class SkippingFakeYoutubeDL(FakeYoutubeDL):
        # Mirrors yt-dlp: an oversized stream is skipped with a screen message only,
        # but the other stream still downloads and a file can still appear.
        def extract_info(self, url: str, download: bool = False):
            if download:
                self.options['logger'].debug(
                    '[download] File is larger than max-filesize (31457280 bytes > 20971520 bytes). Aborting.'
                )
            return super().extract_info(url, download)

    ytdlp = provider(monkeypatch)
    monkeypatch.setattr(YtDlpProvider, '_load_ytdlp', staticmethod(lambda: (SkippingFakeYoutubeDL, DownloadError)))
    selected = ytdlp.select_format(ytdlp.analyze(YOUTUBE_URL), 'mp4', '720p')
    destination = tmp_path / 'job' / 'generated.mp4'

    with pytest.raises(DownloadSizeExceeded):
        ytdlp.download(YOUTUBE_URL, destination, selected)

    assert list(destination.parent.iterdir()) == []


def test_unknown_size_download_is_stopped_at_the_limit(monkeypatch, tmp_path) -> None:
    ytdlp = provider(monkeypatch)
    selected = ytdlp.select_format(ytdlp.analyze(YOUTUBE_URL), 'mp4', '720p')
    destination = tmp_path / 'job' / 'generated.mp4'
    monkeypatch.setattr(settings, 'download_max_bytes', 1000)
    FakeYoutubeDL.progress_events = [
        {'status': 'downloading', 'downloaded_bytes': 900},
        {'status': 'downloading', 'downloaded_bytes': 1001},
    ]

    with pytest.raises(DownloadSizeExceeded):
        ytdlp.download(YOUTUBE_URL, destination, selected)

    assert list(destination.parent.iterdir()) == []


@pytest.mark.parametrize(
    ('ytdlp_message', 'expected_error', 'expected_text'),
    [
        ('ERROR: unable to download video data: HTTP Error 403: Forbidden', ProviderAccessDenied, 'HTTP 403'),
        ('ERROR: HTTP Error 429: Too Many Requests', ProviderRateLimited, 'rate-limiting'),
        ('ERROR: [Errno 54] Connection reset by peer', DownloadInterrupted, 'interrupted'),
        ('ERROR: Failed to resolve host', ProviderUnavailable, 'could not be resolved'),
        ('ERROR: Postprocessing: Conversion failed!', MediaMergeFailed, 'could not merge'),
        ('ERROR: ffmpeg not found. Please install', FFmpegUnavailable, 'FFmpeg is required'),
    ],
)
def test_download_errors_map_to_specific_failures(
    monkeypatch, tmp_path, ytdlp_message, expected_error, expected_text
) -> None:
    ytdlp = provider(monkeypatch)
    selected = ytdlp.select_format(ytdlp.analyze(YOUTUBE_URL), 'mp4', '720p')
    FakeYoutubeDL.error = DownloadError(ytdlp_message)

    with pytest.raises(expected_error) as error:
        ytdlp.download(YOUTUBE_URL, tmp_path / 'job' / 'generated.mp4', selected)

    assert expected_text in str(error.value)


def test_non_ytdlp_errors_are_not_masked_as_provider_outage(monkeypatch, tmp_path) -> None:
    ytdlp = provider(monkeypatch)
    selected = ytdlp.select_format(ytdlp.analyze(YOUTUBE_URL), 'mp4', '720p')
    destination = tmp_path / 'job' / 'generated.mp4'
    FakeYoutubeDL.progress_events = [{'status': 'downloading', 'downloaded_bytes': 8, 'total_bytes': 16}]

    def failing_callback(_downloaded, _total):
        raise OperationalError('UPDATE downloads', {}, Exception('server closed the connection'))

    with pytest.raises(OperationalError):
        ytdlp.download(YOUTUBE_URL, destination, selected, failing_callback)

    assert list(destination.parent.iterdir()) == []


# --- Worker: failure reporting, resilience, timeouts, cleanup ---------------


def test_worker_records_specific_failure_and_logs_the_cause(test_session_factory, tmp_path, app_logs) -> None:
    def refused(_destination, _callback):
        raise ProviderAccessDenied('The media host refused the download (HTTP 403).')

    with test_session_factory() as session:
        processed = run_job(session, LocalTemporaryStorage(tmp_path), ScriptedProvider(refused))

    assert processed.status == 'failed'
    assert processed.error_message == 'The media host refused the download (HTTP 403).'
    failure_logs = [record for record in app_logs.records if 'failed' in record.getMessage()]
    assert failure_logs and failure_logs[0].exc_info is not None
    assert list(tmp_path.iterdir()) == []


def test_worker_survives_database_errors_while_saving_progress(
    test_session_factory, tmp_path, monkeypatch, app_logs
) -> None:
    monkeypatch.setattr(download_worker, 'validate_downloaded_media', lambda _path, _extension: None)

    def unavailable(*_args, **_kwargs):
        raise OperationalError('UPDATE downloads', {}, Exception('database restarting'))

    monkeypatch.setattr(download_worker, 'update_download_progress', unavailable)

    def write_with_progress(destination, callback):
        for downloaded in (10, 20, 30):
            callback(downloaded, 30)
        destination.write_bytes(b'x' * 30)

    with test_session_factory() as session:
        processed = run_job(session, LocalTemporaryStorage(tmp_path), ScriptedProvider(write_with_progress))

    assert processed.status == 'completed'
    assert any('Could not persist progress' in record.getMessage() for record in app_logs.records)


def test_worker_marks_database_failure_with_clear_message(test_session_factory, tmp_path) -> None:
    def database_lost(_destination, _callback):
        raise OperationalError('SELECT 1', {}, Exception('terminating connection due to administrator command'))

    with test_session_factory() as session:
        processed = run_job(session, LocalTemporaryStorage(tmp_path), ScriptedProvider(database_lost))

    assert processed.status == 'failed'
    assert processed.error_message == 'The download service lost its database connection. Please try again.'
    assert 'administrator command' not in processed.error_message


def test_worker_enforces_overall_job_timeout(test_session_factory, tmp_path, monkeypatch) -> None:
    clock = iter([0.0, 30.0, 4000.0])
    monkeypatch.setattr(download_worker, 'perf_counter', lambda: next(clock))
    monkeypatch.setattr(settings, 'download_job_timeout_seconds', 3600)

    def slow_download(destination, callback):
        destination.write_bytes(b'partial')
        callback(10, 100)
        callback(20, 100)

    with test_session_factory() as session:
        processed = run_job(session, LocalTemporaryStorage(tmp_path), ScriptedProvider(slow_download))

    assert processed.status == 'failed'
    assert processed.error_message == 'The download took too long and was stopped. Please try again.'
    assert list(tmp_path.iterdir()) == []


def test_worker_stops_running_jobs_on_shutdown(test_session_factory, tmp_path) -> None:
    def download(destination, callback):
        destination.write_bytes(b'partial')
        callback(10, 100)

    download_worker.shutdown_requested.set()
    try:
        with test_session_factory() as session:
            processed = run_job(session, LocalTemporaryStorage(tmp_path), ScriptedProvider(download))
    finally:
        download_worker.shutdown_requested.clear()

    assert processed.status == 'failed'
    assert processed.error_message == 'The download was interrupted. Please try again.'
    assert list(tmp_path.iterdir()) == []


def test_worker_reports_missing_ffprobe(test_session_factory, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(download_worker.shutil, 'which', lambda _name: None)

    with test_session_factory() as session:
        processed = run_job(session, LocalTemporaryStorage(tmp_path), ScriptedProvider())

    assert processed.status == 'failed'
    assert 'ffprobe' in processed.error_message
    assert list(tmp_path.iterdir()) == []


def test_worker_reports_missing_ffmpeg_for_merged_quality(test_session_factory, tmp_path, monkeypatch) -> None:
    ytdlp = provider(monkeypatch, ffmpeg_path=None)
    FakeYoutubeDL.info = {**VIDEO_INFO, 'formats': VIDEO_INFO['formats'][1:]}
    storage = LocalTemporaryStorage(tmp_path)

    with test_session_factory() as session:
        user = create_user(session)
        job = create_job(session, user.id, source_url=YOUTUBE_URL, platform='unknown', quality='1080p')
        processed = process_download_job(session, job.id, registry=ProviderRegistry([ytdlp]), storage=storage)

    assert processed.status == 'failed'
    assert processed.error_message == 'FFmpeg is required to merge this video quality.'


@pytest.mark.parametrize(
    ('media_format', 'expected_bytes'),
    [
        (MediaFormat('mp4', 'source', filesize=100), 100),
        (MediaFormat('mp4', 'source', filesize=100, requires_merge=True), 200),
        (MediaFormat('mp4', 'source', filesize=None, requires_merge=True), 2 * 1024 * MIB),
    ],
)
def test_worker_reserves_disk_space_for_unknown_sizes_and_merges(
    test_session_factory, tmp_path, monkeypatch, media_format, expected_bytes
) -> None:
    monkeypatch.setattr(download_worker, 'validate_downloaded_media', lambda _path, _extension: None)
    storage = LocalTemporaryStorage(tmp_path)
    requested: list[int | None] = []
    monkeypatch.setattr(storage, 'ensure_available_space', requested.append)

    with test_session_factory() as session:
        processed = run_job(session, storage, ScriptedProvider(media_format=media_format))

    assert processed.status == 'completed'
    assert requested == [expected_bytes]


# --- End-to-end: worker + authenticated streaming file endpoint -------------


def test_successful_job_is_streamed_with_download_headers(
    client, create_authenticated_user, test_session_factory, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(download_worker, 'validate_downloaded_media', lambda _path, _extension: None)
    ytdlp = provider(monkeypatch)
    content = bytes(range(256)) * 4096  # 1 MiB, larger than one response chunk
    FakeYoutubeDL.output_bytes = content
    storage = LocalTemporaryStorage(tmp_path)
    monkeypatch.setattr(downloads_route, 'temporary_storage', storage)
    registered, headers = create_authenticated_user('stream-owner@example.com')

    with test_session_factory() as session:
        job = create_job(
            session, UUID(registered['id']), source_url=YOUTUBE_URL, platform='unknown', quality='720p'
        )
        processed = process_download_job(session, job.id, registry=ProviderRegistry([ytdlp]), storage=storage)
        assert processed.status == 'completed'

    response = client.get(f'/api/downloads/{job.id}/file', headers=headers)
    assert response.status_code == 200
    assert response.content == content
    assert response.headers['content-type'] == 'video/mp4'
    assert response.headers['content-length'] == str(len(content))
    assert response.headers['content-disposition'] == f'attachment; filename="DownloadIt-{job.id}.mp4"'
    assert response.headers['cache-control'] == 'private, no-store'
    assert response.headers['x-content-type-options'] == 'nosniff'

    # TestClient buffers bodies, so drive the ASGI app directly to observe that the
    # file is sent as many bounded chunks rather than one in-memory body.
    body_sizes = anyio.run(asgi_body_chunk_sizes, f'/api/downloads/{job.id}/file', headers['Authorization'])
    assert sum(body_sizes) == len(content)
    assert len(body_sizes) > 1
    assert max(body_sizes) <= 256 * 1024

    partial = client.get(f'/api/downloads/{job.id}/file', headers={**headers, 'Range': 'bytes=0-99'})
    assert partial.status_code == 206
    assert partial.content == content[:100]


# --- Recovery and cleanup ----------------------------------------------------


def test_startup_recovery_fails_interrupted_jobs_only(test_session_factory) -> None:
    with test_session_factory() as session:
        user = create_user(session)
        pending = create_job(session, user.id)
        processing = create_job(session, user.id, status='processing')
        completed = create_job(session, user.id, status='completed')

        assert fail_interrupted_jobs(session) == 2
        for job in (pending, processing, completed):
            session.refresh(job)

    assert pending.status == processing.status == 'failed'
    assert processing.error_message == INTERRUPTED_DOWNLOAD_ERROR
    assert completed.status == 'completed'


def test_app_startup_recovers_jobs_and_tolerates_database_outage(
    test_session_factory, tmp_path, monkeypatch, app_logs
) -> None:
    monkeypatch.setattr(settings, 'download_recover_jobs_on_startup', True)
    monkeypatch.setattr(settings, 'download_storage_dir', tmp_path)
    with test_session_factory() as session:
        job = create_job(session, create_user(session).id, status='processing')

    monkeypatch.setattr(main_module, 'SessionLocal', test_session_factory)
    with TestClient(app):
        pass
    with test_session_factory() as session:
        assert session.get(Download, job.id).status == 'failed'

    def unavailable_session():
        raise OperationalError('SELECT 1', {}, Exception('connection refused'))

    monkeypatch.setattr(main_module, 'SessionLocal', unavailable_session)
    with TestClient(app) as started:
        assert started.get('/').status_code == 200
    assert any('Startup recovery skipped' in record.getMessage() for record in app_logs.records)


# --- Concurrency -------------------------------------------------------------


def test_active_download_limit_per_user(client, create_authenticated_user, monkeypatch) -> None:
    monkeypatch.setattr(settings, 'download_max_active_jobs_per_user', 2)
    _, headers = create_authenticated_user('busy@example.com')
    _, other_headers = create_authenticated_user('other@example.com')
    body = {'source_url': SAMPLE_URL, 'format': 'mp4', 'quality': 'source'}

    responses = [client.post('/api/downloads', json=body, headers=headers) for _ in range(3)]
    other = client.post('/api/downloads', json=body, headers=other_headers)

    assert [response.status_code for response in responses] == [201, 201, 429]
    assert 'already have 2 downloads in progress' in responses[2].json()['detail']['message']
    assert other.status_code == 201


def test_job_queue_bounds_concurrent_jobs(monkeypatch) -> None:
    lock = threading.Lock()
    running = 0
    peak = 0
    finished: list[UUID] = []

    def fake_job(download_id: UUID) -> None:
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.05)
        with lock:
            running -= 1
            finished.append(download_id)

    monkeypatch.setattr(job_queue_module, 'process_download_job_in_background', fake_job)
    queue = InProcessDownloadJobQueue(max_workers=2)
    job_ids = [uuid4() for _ in range(5)]
    for job_id in job_ids:
        queue.submit(job_id)
    queue._executor.shutdown(wait=True)

    assert peak == 2
    assert sorted(finished) == sorted(job_ids)


def test_concurrent_jobs_complete_in_isolated_storage(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(download_worker, 'validate_downloaded_media', lambda _path, _extension: None)
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'jobs.db'}", connect_args={'check_same_thread': False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    storage = LocalTemporaryStorage(tmp_path / 'storage')
    both_downloading = threading.Barrier(2, timeout=5)

    def overlapping_download(destination, _callback):
        both_downloading.wait()
        destination.write_bytes(destination.parent.name.encode())

    with factory() as session:
        user = create_user(session)
        job_ids = [create_job(session, user.id).id for _ in range(2)]

    errors: list[BaseException] = []

    def run(job_id: UUID) -> None:
        try:
            with factory() as session:
                process_download_job(
                    session, job_id, registry=ProviderRegistry([ScriptedProvider(overlapping_download)]), storage=storage
                )
        except BaseException as exc:  # surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(job_id,)) for job_id in job_ids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert errors == []
    with factory() as session:
        jobs = [session.get(Download, job_id) for job_id in job_ids]
    assert [job.status for job in jobs] == ['completed', 'completed']
    for job in jobs:
        path = storage.resolve_relative_path(job.file_path)
        assert path.parent.name == str(job.id)
        assert path.read_bytes() == str(job.id).encode()
    engine.dispose()


# --- API error reporting -----------------------------------------------------


def test_database_outage_returns_message_and_logs_without_sql_parameters(client, app_logs) -> None:
    def unavailable_database():
        raise OperationalError(
            'INSERT INTO users (email, hashed_password) VALUES (?, ?)',
            ('person@example.com', 'argon2-secret-hash'),
            Exception('connection to server at "localhost", port 5432 failed: Connection refused'),
        )
        yield

    original_override = app.dependency_overrides[get_db]
    app.dependency_overrides[get_db] = unavailable_database
    try:
        response = client.get('/api/downloads')
    finally:
        app.dependency_overrides[get_db] = original_override

    assert response.status_code == 503
    assert response.json()['detail']['message'] == 'The DownloadIt database is unavailable. Please try again shortly.'
    logged = '\n'.join(record.getMessage() for record in app_logs.records)
    assert 'Database error during GET /api/downloads' in logged
    assert 'Connection refused' in logged
    assert 'argon2-secret-hash' not in logged
    assert 'hashed_password' not in logged


def test_expired_job_cleanup_runs_after_each_background_job(test_session_factory, tmp_path, monkeypatch) -> None:
    storage = LocalTemporaryStorage(tmp_path)
    monkeypatch.setattr(download_worker, 'temporary_storage', storage)
    monkeypatch.setattr(download_worker, 'SessionLocal', test_session_factory)
    monkeypatch.setattr(download_worker, 'process_download_job', lambda _db, _download_id: None)
    with test_session_factory() as session:
        expired = create_job(
            session,
            create_user(session).id,
            status='completed',
            completed_at=datetime.now(timezone.utc) - timedelta(hours=2),
            expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        expired_file = storage.create_destination(expired.id, '.mp4')
        expired_file.write_bytes(b'old')
        expired.file_path = storage.relative_path(expired_file)
        session.commit()

    download_worker.process_download_job_in_background(uuid4())

    assert not expired_file.exists()
    with test_session_factory() as session:
        assert session.get(Download, expired.id).status == 'expired'
