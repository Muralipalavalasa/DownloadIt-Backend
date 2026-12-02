import json
import logging
import os
import shutil
import subprocess
import threading
from pathlib import Path
from time import monotonic, perf_counter
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models.download import Download
from app.core.config import settings
from app.providers.errors import (
    DownloadInterrupted,
    DownloadSizeExceeded,
    DownloadTimeout,
    FFprobeUnavailable,
    MediaProcessingError,
    public_job_error,
)
from app.providers.registry import ProviderRegistry, default_provider_registry
from app.services.download_service import (
    mark_completed,
    mark_failed,
    mark_processing,
    update_download_progress,
)
from app.services.storage_cleanup import cleanup_temporary_storage
from app.services.storage_service import LocalTemporaryStorage, StoragePathError

temporary_storage = LocalTemporaryStorage()
logger = logging.getLogger(__name__)
# Set on application shutdown so running jobs stop at their next progress update
# instead of keeping the process alive until the download finishes.
shutdown_requested = threading.Event()


def validate_downloaded_media(path: Path, expected_extension: str) -> None:
    ffprobe = shutil.which('ffprobe')
    if ffprobe is None:
        raise FFprobeUnavailable('ffprobe (part of FFmpeg) is required to validate downloaded media.')
    try:
        result = subprocess.run(
            [
                ffprobe,
                '-v', 'error',
                '-show_entries', 'format=format_name:stream=codec_type',
                '-of', 'json',
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=settings.download_validation_timeout_seconds,
            check=False,
        )
        if result.returncode != 0:
            raise MediaProcessingError('Downloaded media could not be validated.')
        metadata = json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        raise MediaProcessingError('Downloaded media could not be validated.') from exc

    format_info = metadata.get('format')
    format_names = set(format_info.get('format_name', '').split(',')) if isinstance(format_info, dict) else set()
    streams = metadata.get('streams')
    stream_types = {
        stream.get('codec_type')
        for stream in streams
        if isinstance(stream, dict)
    } if isinstance(streams, list) else set()

    if expected_extension == '.mp4':
        valid_media = 'mp4' in format_names and 'video' in stream_types
    elif expected_extension == '.m4a':
        valid_media = 'm4a' in format_names and 'audio' in stream_types and 'video' not in stream_types
    else:
        valid_media = False
    if not valid_media:
        raise MediaProcessingError('Downloaded media does not match the selected format.')


def process_download_job(
    db: Session,
    download_id: UUID,
    registry: ProviderRegistry | None = None,
    storage: LocalTemporaryStorage | None = None,
) -> Download | None:
    download = db.get(Download, download_id)
    if download is None or download.status != 'pending':
        return download

    active_registry = registry or default_provider_registry
    active_storage = storage or temporary_storage
    job_label = f'{download.format}/{download.quality}'
    destination: Path | None = None
    completed = False
    started_at = perf_counter()
    last_progress_write = 0.0
    progress_write_failed = False

    def report_progress(downloaded_bytes: int, total_bytes: int | None) -> None:
        nonlocal last_progress_write, progress_write_failed
        if shutdown_requested.is_set():
            raise DownloadInterrupted('The server is shutting down.')
        if downloaded_bytes > settings.download_max_bytes:
            raise DownloadSizeExceeded(settings.download_max_bytes)
        if perf_counter() - started_at > settings.download_job_timeout_seconds:
            raise DownloadTimeout('The download exceeded the configured job timeout.')
        current_time = monotonic()
        if last_progress_write == 0.0 or current_time - last_progress_write >= 1.0:
            last_progress_write = current_time
            try:
                update_download_progress(db, download, downloaded_bytes, total_bytes)
            except SQLAlchemyError:
                # Progress is informational; a brief database outage must not abort
                # a download that is otherwise healthy.
                db.rollback()
                if not progress_write_failed:
                    logger.warning(
                        'Could not persist progress for download job %s; continuing.',
                        download_id,
                        exc_info=True,
                    )
                progress_write_failed = True

    mark_processing(db, download)
    try:
        provider = active_registry.get_provider(download.source_url)
        media_info = provider.analyze(download.source_url)
        download.platform = media_info.platform or provider.platform_for(download.source_url).value
        selected_format = provider.select_format(media_info, download.format, download.quality)
        # Unknown sizes reserve the full limit. Merging keeps both source streams on
        # disk until FFmpeg has written the output, so it needs roughly twice the space.
        required_bytes = selected_format.filesize or settings.download_max_bytes
        if selected_format.requires_merge:
            required_bytes *= 2
        active_storage.ensure_available_space(required_bytes)
        destination = active_storage.create_destination(download.id, selected_format.extension)
        provider.download(download.source_url, destination, selected_format, report_progress)
        if not destination.is_file() or destination.is_symlink() or destination.stat().st_size == 0:
            raise MediaProcessingError('The downloaded file is unavailable.')
        os.chmod(destination, 0o600)
        file_size = destination.stat().st_size
        if file_size > settings.download_max_bytes:
            raise DownloadSizeExceeded(settings.download_max_bytes)
        relative_path = active_storage.relative_path(destination)
        job_files = list(destination.parent.iterdir())
        if job_files != [destination]:
            raise MediaProcessingError('Temporary download files remain after processing.')
        validate_downloaded_media(destination, selected_format.extension)
        mark_completed(db, download, media_info.title, relative_path, file_size)
        completed = True
        logger.info(
            'Download job %s completed: %s, %d bytes in %.1fs.',
            download_id,
            job_label,
            file_size,
            perf_counter() - started_at,
        )
    except Exception as exc:
        safe_error = public_job_error(exc)
        logger.error(
            'Download job %s failed (%s): %s',
            download_id,
            job_label,
            safe_error,
            exc_info=exc,
        )
        try:
            db.rollback()
            db.refresh(download)
            mark_failed(db, download, safe_error)
        except SQLAlchemyError:
            # The job row stays 'processing'; startup recovery marks it failed.
            logger.exception('Could not record the failure of download job %s.', download_id)
    finally:
        if not completed:
            try:
                active_storage.remove_job_directory(download.id)
            except (OSError, StoragePathError):
                logger.exception('Could not clean temporary files for a failed download job.')
    return download


def process_download_job_in_background(download_id: UUID) -> None:
    try:
        with SessionLocal() as db:
            process_download_job(db, download_id)
            cleanup_temporary_storage(db, temporary_storage)
    except Exception:
        logger.exception('Download job %s crashed outside normal error handling.', download_id)
