import errno

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError


class ProviderError(Exception):
    pass


class UnsupportedPlatform(ProviderError):
    def __init__(self, platform: str = 'unknown') -> None:
        self.platform = platform
        super().__init__('Platform is not currently supported.')


class InvalidMediaUrl(ProviderError):
    pass


class ProviderUnavailable(ProviderError):
    pass


class ProviderRateLimited(ProviderUnavailable):
    pass


class MediaNotDownloadable(ProviderError):
    pass


class ProviderAccessDenied(MediaNotDownloadable):
    pass


def _format_size(bytes_count: int) -> str:
    value = float(bytes_count)
    for unit in ('bytes', 'KB', 'MB', 'GB', 'TB'):
        if value < 1024 or unit == 'TB':
            return f'{int(value)} {unit}' if value.is_integer() else f'{value:.1f} {unit}'
        value /= 1024
    return f'{bytes_count} bytes'


class DownloadSizeExceeded(MediaNotDownloadable):
    def __init__(self, maximum_bytes: int) -> None:
        self.maximum_bytes = maximum_bytes
        super().__init__(
            f'The media file exceeds the maximum supported download size of '
            f'{_format_size(maximum_bytes)}.'
        )


class InsufficientStorage(ProviderError):
    pass


class DownloadTimeout(ProviderError):
    pass


class DownloadInterrupted(ProviderError):
    pass


class FFmpegUnavailable(ProviderError):
    pass


class RequestedQualityUnavailable(ProviderError):
    pass


class AuthorizationRequired(ProviderError):
    pass


class MediaProcessingError(ProviderError):
    pass


class MediaMergeFailed(MediaProcessingError):
    pass


class FFprobeUnavailable(FFmpegUnavailable, MediaProcessingError):
    pass


class TooManyActiveDownloads(ProviderError):
    pass


GENERIC_JOB_ERROR = "We couldn't prepare this download. Please try again."


def public_job_error(error: BaseException) -> str:
    """Return the message stored on a failed job.

    Every ProviderError message is written by this application, never copied from
    upstream output, so curated subclasses can be shown as-is. Anything else
    (unexpected exceptions, generic processing failures) gets the generic message;
    the worker logs the real cause.
    """
    if isinstance(error, OSError) and error.errno in {errno.ENOSPC, errno.EDQUOT}:
        return 'There is not enough temporary storage to prepare this download.'
    if isinstance(error, SQLAlchemyError):
        return 'The download service lost its database connection. Please try again.'
    if isinstance(error, (DownloadSizeExceeded, FFmpegUnavailable, ProviderUnavailable, MediaNotDownloadable, MediaMergeFailed)):
        return str(error)
    if isinstance(error, InsufficientStorage):
        return 'There is not enough temporary storage to prepare this download.'
    if isinstance(error, DownloadTimeout):
        return 'The download took too long and was stopped. Please try again.'
    if isinstance(error, DownloadInterrupted):
        return 'The download was interrupted. Please try again.'
    if isinstance(error, RequestedQualityUnavailable):
        return 'Requested quality is not available for this video.'
    return GENERIC_JOB_ERROR


def to_http_exception(error: ProviderError) -> HTTPException:
    if isinstance(error, DownloadSizeExceeded):
        status_code = 413
        public_message = str(error)
    elif isinstance(error, InsufficientStorage):
        status_code = 507
        public_message = 'There is not enough temporary storage to prepare this download.'
    elif isinstance(error, DownloadTimeout):
        status_code = 504
        public_message = 'The media provider took too long to respond. Please try again.'
    elif isinstance(error, DownloadInterrupted):
        status_code = 502
        public_message = 'The download was interrupted. Please try again.'
    elif isinstance(error, ProviderUnavailable):
        status_code = 503
        public_message = 'Media provider is temporarily unavailable.'
    elif isinstance(error, FFmpegUnavailable):
        status_code = 503
        public_message = 'FFmpeg is required for this video/audio operation.'
    elif isinstance(error, RequestedQualityUnavailable):
        status_code = 400
        public_message = 'Requested quality is not available for this video.'
    elif isinstance(error, TooManyActiveDownloads):
        status_code = 429
        public_message = str(error)
    elif isinstance(error, AuthorizationRequired):
        status_code = 400
        public_message = 'Confirm you are authorized to download this media and that the platform permits it.'
    elif isinstance(error, MediaProcessingError):
        status_code = 502
        public_message = 'Media provider processing failed.'
    elif isinstance(error, InvalidMediaUrl):
        status_code = 422
        public_message = 'Enter a valid media URL.'
    elif isinstance(error, UnsupportedPlatform):
        status_code = 400
        public_message = 'Platform is not currently supported.'
    else:
        status_code = 400
        public_message = 'Media cannot be downloaded from this provider.'

    platform = error.platform if isinstance(error, UnsupportedPlatform) else None
    detail: dict[str, str | bool] = {
        'success': False,
        'message': public_message,
    }
    if platform is not None:
        detail['platform'] = platform
    return HTTPException(status_code=status_code, detail=detail)