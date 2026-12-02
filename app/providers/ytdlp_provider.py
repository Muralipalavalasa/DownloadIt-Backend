import ipaddress
import logging
import shutil
import socket
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from app.core.config import settings
from app.core.network_security import public_network_dns_guard
from app.providers.base import MediaFormat, MediaMetadata, Platform, ProgressCallback
from app.providers.errors import (
    DownloadInterrupted,
    DownloadSizeExceeded,
    DownloadTimeout,
    FFmpegUnavailable,
    InvalidMediaUrl,
    MediaMergeFailed,
    MediaNotDownloadable,
    ProviderAccessDenied,
    ProviderError,
    ProviderRateLimited,
    ProviderUnavailable,
    RequestedQualityUnavailable,
    UnsupportedPlatform,
)

QUALITY_HEIGHTS = {'1080p': 1080, '720p': 720, '480p': 480, '360p': 360}
# Widescreen/cinemascope encodes (e.g. 1920x804) and slightly cropped ones
# (e.g. 1918x1080) still belong to their nominal quality bucket.
QUALITY_HEIGHT_TOLERANCE = 0.03

logger = logging.getLogger(__name__)


def _retry_backoff(attempt: int) -> float:
    return float(min(2 ** attempt, 10))


@dataclass(frozen=True)
class _YtDlpPlan:
    selector: str
    requires_ffmpeg: bool = False


class _YtDlpLogger:
    """Forward yt-dlp's warnings and errors to application logging; drop debug chatter."""

    def __init__(self) -> None:
        self.max_filesize_exceeded = False

    def debug(self, message: str) -> None:
        # yt-dlp skips a stream over max_filesize with only this screen message and no
        # exception; a merge would then silently lose that stream.
        if 'larger than max-filesize' in message:
            self.max_filesize_exceeded = True

    def warning(self, message: str) -> None:
        logger.warning('yt-dlp: %s', message[:1000])

    def error(self, message: str) -> None:
        logger.error('yt-dlp: %s', message[:1000])


class YtDlpProvider:
    platform = Platform.UNKNOWN
    display_name = 'yt-dlp'
    requires_authorization = True

    @property
    def is_enabled(self) -> bool:
        return settings.ytdlp_enabled

    @property
    def supported_platforms(self) -> tuple[Platform, ...]:
        platforms = []
        if settings.ytdlp_twitter_enabled:
            platforms.append(Platform.TWITTER)
        return tuple(platforms)

    def can_handle(self, url: str) -> bool:
        try:
            parsed = urlsplit(url)
            hostname = parsed.hostname
        except ValueError:
            return False
        if not (self.is_enabled and parsed.scheme in {'http', 'https'} and bool(hostname)):
            return False
        if settings.ytdlp_twitter_enabled and self._is_twitter_url(hostname):
            return True
        return self.is_enabled

    def platform_for(self, url: str) -> Platform:
        if settings.ytdlp_twitter_enabled and self._is_twitter_url_full(url):
            return Platform.TWITTER
        return Platform.UNKNOWN

    @staticmethod
    def _is_twitter_url(hostname: str) -> bool:
        normalized = (hostname or '').lower().rstrip('.')
        return normalized in {
            'x.com',
            'www.x.com',
            'twitter.com',
            'www.twitter.com',
            'mobile.twitter.com',
        }

    @staticmethod
    def _is_twitter_url_full(url: str) -> bool:
        try:
            parsed = urlsplit(url)
            hostname = parsed.hostname
            return YtDlpProvider._is_twitter_url(hostname)
        except ValueError:
            return False

    def validate_url(self, url: str) -> None:
        try:
            parsed = urlsplit(url)
            hostname = (parsed.hostname or '').lower().rstrip('.')
            port = parsed.port
        except ValueError as exc:
            raise InvalidMediaUrl('Enter a valid media URL.') from exc
        if parsed.scheme not in {'http', 'https'}:
            raise InvalidMediaUrl('Only HTTP and HTTPS media URLs are accepted.')
        if (
            not hostname
            or hostname == 'localhost'
            or hostname.endswith(('.localhost', '.local', '.internal', '.lan'))
        ):
            raise InvalidMediaUrl('Local and internal network URLs are not accepted.')
        if parsed.username is not None or parsed.password is not None:
            raise InvalidMediaUrl('Credentials are not accepted in media URLs.')
        allowed_ports = (None, 80) if parsed.scheme == 'http' else (None, 443)
        if port not in allowed_ports:
            raise InvalidMediaUrl('This media URL is not valid.')
        try:
            address = ipaddress.ip_address(hostname)
            addresses = {address}
        except ValueError:
            if '.' not in hostname:
                raise InvalidMediaUrl('Local and internal network URLs are not accepted.')
            try:
                addresses = {
                    ipaddress.ip_address(item[4][0])
                    for item in socket.getaddrinfo(
                        hostname,
                        port or (443 if parsed.scheme == 'https' else 80),
                        type=socket.SOCK_STREAM,
                    )
                }
            except socket.gaierror as exc:
                raise ProviderUnavailable('Media host could not be resolved.') from exc
        if not addresses or any(not item.is_global for item in addresses):
            raise InvalidMediaUrl('Private network addresses are not accepted.')
        if parsed.path.rstrip('/').lower() == '/playlist':
            raise MediaNotDownloadable('Playlists are not supported.')

    def supports_format(self, output_format: str, quality: str) -> bool:
        return (
            output_format == 'mp4' and quality in {'best', *QUALITY_HEIGHTS}
        ) or (output_format == 'm4a' and quality == 'audio')

    def validate_download_options(self, output_format: str, quality: str) -> None:
        if not self.supports_format(output_format, quality):
            raise RequestedQualityUnavailable('Requested format is not available for this video.')

    def validate_selection(self, url: str, output_format: str, quality: str) -> None:
        self.validate_url(url)
        self.validate_download_options(output_format, quality)

    def analyze(self, url: str) -> MediaMetadata:
        self.validate_url(url)
        YoutubeDL, DownloadError = self._load_ytdlp()
        try:
            with public_network_dns_guard(), YoutubeDL(self._base_options()) as ydl:
                info = ydl.extract_info(url, download=False)
        except DownloadError as exc:
            raise self._map_download_error(exc) from exc
        except Exception as exc:
            logger.exception('yt-dlp analysis failed unexpectedly.')
            raise ProviderUnavailable('The media provider is temporarily unavailable.') from exc

        if (
            not isinstance(info, dict)
            or info.get('_type') in {'playlist', 'multi_video'}
            or info.get('entries')
        ):
            raise MediaNotDownloadable('Playlists are not supported.')

        raw_formats = info.get('formats')
        if not isinstance(raw_formats, list):
            raw_formats = []
        ffmpeg_path = shutil.which('ffmpeg')
        media_formats, merge_formats = self._available_formats(raw_formats, ffmpeg_path is not None)
        if not media_formats and merge_formats and ffmpeg_path is None:
            raise FFmpegUnavailable(
                'FFmpeg is required to merge the available video and audio streams.'
            )
        if not media_formats:
            raise MediaNotDownloadable(
                'No supported downloadable formats were found for this video.'
            )

        duration_value = info.get('duration')
        duration = None
        if isinstance(duration_value, (int, float)) and duration_value >= 0:
            duration = str(timedelta(seconds=int(duration_value)))
        webpage_url = info.get('webpage_url')
        if (
            not isinstance(webpage_url, str)
            or urlsplit(webpage_url).scheme not in {'http', 'https'}
        ):
            webpage_url = url
        extractor = info.get('extractor_key') or info.get('extractor')
        extractor_name = extractor if isinstance(extractor, str) else 'Unknown'
        platform_name = extractor_name.lower().replace(' ', '_')

        return MediaMetadata(
            title=info.get('title') if isinstance(info.get('title'), str) else None,
            duration=duration,
            thumbnail=info.get('thumbnail') if isinstance(info.get('thumbnail'), str) else None,
            available_formats=tuple(media_formats),
            content_type='video/mp4',
            extension='.mp4',
            webpage_url=webpage_url,
            uploader=(
                (info.get('uploader') or info.get('channel'))
                if isinstance(info.get('uploader') or info.get('channel'), str)
                else None
            ),
            provider_data={'merge_formats': tuple(merge_formats)},
            platform=platform_name,
            extractor=extractor_name,
            requires_authorization=True,
        )

    def select_format(
        self,
        metadata: MediaMetadata,
        output_format: str,
        quality: str,
    ) -> MediaFormat:
        self.validate_download_options(output_format, quality)
        selected = next(
            (
                item
                for item in metadata.available_formats
                if item.format == output_format and item.quality == quality
            ),
            None,
        )
        if selected is not None:
            return selected
        if (
            quality in (metadata.provider_data or {}).get('merge_formats', ())
            and shutil.which('ffmpeg') is None
        ):
            raise FFmpegUnavailable('FFmpeg is required to merge this video quality.')
        raise RequestedQualityUnavailable('Requested quality is not available for this video.')

    def download(
        self,
        url: str,
        destination: Path,
        media_format: MediaFormat,
        progress_callback: ProgressCallback | None = None,
    ) -> None:
        self.validate_url(url)
        YoutubeDL, DownloadError = self._load_ytdlp()
        plan = media_format.provider_data
        if not isinstance(plan, _YtDlpPlan):
            raise RequestedQualityUnavailable('Requested format is not available for this video.')
        ffmpeg_path = shutil.which('ffmpeg')
        if plan.requires_ffmpeg and ffmpeg_path is None:
            raise FFmpegUnavailable('FFmpeg is required to merge this video and audio format.')

        # A merged download fetches the video and audio streams one after another.
        # yt-dlp reports (and enforces max_filesize) per stream, so track the bytes
        # of finished streams to enforce the limit and report progress on the total.
        finished_bytes = 0

        def progress_hook(state: dict[str, Any]) -> None:
            nonlocal finished_bytes
            status = state.get('status')
            downloaded = state.get('downloaded_bytes')
            if status == 'finished':
                stream_bytes = downloaded if isinstance(downloaded, int) else state.get('total_bytes')
                finished_bytes += stream_bytes if isinstance(stream_bytes, int) else 0
                return
            if status != 'downloading' or not isinstance(downloaded, int):
                return
            overall_downloaded = finished_bytes + downloaded
            if overall_downloaded > settings.download_max_bytes:
                raise DownloadSizeExceeded(settings.download_max_bytes)
            if progress_callback is not None:
                progress_callback(overall_downloaded, self._expected_total(state, finished_bytes))

        ytdlp_logger = _YtDlpLogger()
        options = self._base_options()
        options.update(
            {
                'logger': ytdlp_logger,
                'format': plan.selector,
                'outtmpl': str(destination.with_suffix('')) + '.%(ext)s',
                'max_filesize': settings.download_max_bytes,
                'progress_hooks': [progress_hook],
                'overwrites': False,
                'nopart': False,
                'skip_download': False,
            }
        )
        if plan.requires_ffmpeg:
            options['ffmpeg_location'] = ffmpeg_path
            options['merge_output_format'] = 'mp4'

        try:
            with public_network_dns_guard(), YoutubeDL(options) as ydl:
                ydl.extract_info(url, download=True)
            if ytdlp_logger.max_filesize_exceeded:
                raise DownloadSizeExceeded(settings.download_max_bytes)
            if not destination.is_file():
                raise MediaNotDownloadable('The downloaded file is unavailable.')
            if destination.stat().st_size > settings.download_max_bytes:
                raise DownloadSizeExceeded(settings.download_max_bytes)
        except ProviderError:
            # Raised by this provider or by the progress callback (size cap, timeout).
            self._cleanup_output(destination)
            raise
        except DownloadError as exc:
            self._cleanup_output(destination)
            mapped = self._map_download_error(exc)
            logger.warning(
                'yt-dlp download failed (%s): %s',
                type(mapped).__name__,
                str(exc)[:1000],
            )
            raise mapped from exc
        except BaseException:
            # Not a yt-dlp failure (e.g. a database error raised from the progress
            # callback, or a worker shutdown): clean up and let the caller see the
            # real exception instead of masking it as a provider outage.
            self._cleanup_output(destination)
            raise

    @staticmethod
    def _expected_total(state: dict[str, Any], finished_bytes: int) -> int | None:
        info = state.get('info_dict')
        requested = info.get('requested_formats') if isinstance(info, dict) else None
        if isinstance(requested, (list, tuple)) and requested:
            sizes = [
                item.get('filesize') or item.get('filesize_approx')
                for item in requested
                if isinstance(item, dict)
            ]
            if len(sizes) == len(requested) and all(isinstance(size, int) and size > 0 for size in sizes):
                return sum(sizes)
        total = state.get('total_bytes') or state.get('total_bytes_estimate')
        if isinstance(total, (int, float)) and total > 0:
            return finished_bytes + int(total)
        return None

    def _base_options(self) -> dict[str, Any]:
        return {
            'quiet': True,
            'no_warnings': True,
            'noplaylist': True,
            'skip_download': True,
            'ignoreerrors': False,
            'cachedir': False,
            'proxy': '',
            'concurrent_fragment_downloads': 1,
            'socket_timeout': settings.download_read_timeout_seconds,
            # Transient connection resets are common on long media downloads; yt-dlp
            # resumes the partial stream on each retry, with a capped backoff.
            'retries': 5,
            'fragment_retries': 5,
            'retry_sleep_functions': {
                'http': _retry_backoff,
                'fragment': _retry_backoff,
            },
            'restrictfilenames': True,
            'logger': _YtDlpLogger(),
        }

    @staticmethod
    def _load_ytdlp():
        try:
            from yt_dlp import YoutubeDL
            from yt_dlp.utils import DownloadError
        except ImportError as exc:
            raise ProviderUnavailable('The yt-dlp provider is not installed.') from exc
        return YoutubeDL, DownloadError

    def _available_formats(
        self,
        formats: list[dict[str, Any]],
        ffmpeg_available: bool,
    ) -> tuple[list[MediaFormat], list[str]]:
        video = [item for item in formats if self._has_video(item) and item.get('ext') == 'mp4']
        audio = [item for item in formats if self._has_audio(item) and item.get('ext') == 'm4a']
        combined = [item for item in video if self._has_audio(item)]
        separate_video = [item for item in video if not self._has_audio(item)]
        best_audio = self._best_audio(audio)
        # (nominal height, format) pairs; 'best' is chosen from these after size filtering.
        candidates: list[tuple[int, MediaFormat]] = []
        merge_formats: list[str] = []

        def add_candidate(video_format: dict[str, Any], quality: str, combined_stream: bool) -> None:
            if combined_stream:
                plan = _YtDlpPlan(self._dimension_selector('best', video_format, combined))
                media_format = self._to_media_format(video_format, 'mp4', quality, plan)
            elif best_audio is None:
                plan = _YtDlpPlan(self._dimension_selector('best', video_format, separate_video))
                media_format = self._to_media_format(video_format, 'mp4', quality, plan)
            elif not ffmpeg_available:
                merge_formats.append(quality)
                return
            else:
                selector = (
                    self._dimension_selector('bestvideo', video_format, separate_video)
                    + '+bestaudio[ext=m4a]'
                )
                plan = _YtDlpPlan(selector, requires_ffmpeg=True)
                media_format = self._to_media_format(video_format, 'mp4', quality, plan, best_audio)
            candidates.append((self._display_height(video_format), media_format))

        for quality, height in QUALITY_HEIGHTS.items():
            combined_at_height = [item for item in combined if self._display_height(item) == height]
            separate_at_height = [item for item in separate_video if self._display_height(item) == height]
            if combined_at_height:
                add_candidate(self._highest(combined_at_height), quality, combined_stream=True)
            elif separate_at_height:
                add_candidate(self._highest(separate_at_height), quality, combined_stream=False)

        # The top streams may be above the named buckets (1440p, 4K, ...).
        if combined:
            add_candidate(self._highest(combined), 'best', combined_stream=True)
        if separate_video:
            add_candidate(self._highest(separate_video), 'best', combined_stream=False)

        eligible = [
            (height, item) for height, item in candidates
            if item.filesize is None or item.filesize <= settings.download_max_bytes
        ]
        if not eligible and candidates:
            raise DownloadSizeExceeded(settings.download_max_bytes)

        available: list[MediaFormat] = []
        if eligible:
            # Highest resolution within the size limit; on a tie prefer a stream
            # that needs no FFmpeg merge.
            _, best = max(eligible, key=lambda pair: (pair[0], not pair[1].requires_merge))
            available.append(replace(best, quality='best'))
            merge_formats = [quality for quality in merge_formats if quality != 'best']
        available.extend(item for _, item in eligible if item.quality != 'best')

        audio_format = self._best_audio(
            [item for item in audio if self._reported_size(item) <= settings.download_max_bytes]
        )
        if audio_format is not None:
            available.append(
                self._to_media_format(
                    audio_format,
                    'm4a',
                    'audio',
                    _YtDlpPlan('bestaudio[ext=m4a]'),
                )
            )
        return available, merge_formats

    @staticmethod
    def _reported_size(media_format: dict[str, Any]) -> int:
        size = media_format.get('filesize') or media_format.get('filesize_approx')
        return size if isinstance(size, int) else 0

    @staticmethod
    def _known_size(media_format: dict[str, Any]) -> int | None:
        size = media_format.get('filesize') or media_format.get('filesize_approx')
        return size if isinstance(size, int) and size > 0 else None

    @staticmethod
    def _has_video(media_format: dict[str, Any]) -> bool:
        return media_format.get('vcodec') not in (None, 'none')

    @staticmethod
    def _has_audio(media_format: dict[str, Any]) -> bool:
        return media_format.get('acodec') not in (None, 'none')

    @staticmethod
    def _highest(formats: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not formats:
            return None
        # Within a resolution prefer H.264, which plays in every common player;
        # AV1/VP9 in MP4 does not (e.g. QuickTime on many Macs).
        return max(
            formats,
            key=lambda item: (
                YtDlpProvider._display_height(item),
                YtDlpProvider._codec_family(item) == 'avc1',
            ),
        )

    @staticmethod
    def _codec_family(media_format: dict[str, Any]) -> str:
        vcodec = media_format.get('vcodec')
        return vcodec.split('.', 1)[0].lower() if isinstance(vcodec, str) else ''


    @staticmethod
    def _best_audio(formats: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not formats:
            return None

        def bitrate(item: dict[str, Any]) -> float:
            value = item.get('abr') or item.get('tbr')
            return float(value) if isinstance(value, (int, float)) else 0.0

        return max(formats, key=bitrate)

    @staticmethod
    def _display_height(media_format: dict[str, Any]) -> int:
        """Nominal quality height: 1920x804 and 1080x1920 are both 1080p."""
        width = media_format.get('width')
        height = media_format.get('height')
        if isinstance(width, int) and isinstance(height, int):
            nominal = max(min(width, height), round(max(width, height) * 9 / 16))
        elif isinstance(height, int):
            nominal = height
        else:
            return 0
        for standard in QUALITY_HEIGHTS.values():
            if abs(nominal - standard) <= standard * QUALITY_HEIGHT_TOLERANCE:
                return standard
        return nominal

    @staticmethod
    def _dimension_selector(
        selector: str,
        media_format: dict[str, Any],
        pool: list[dict[str, Any]] = (),
    ) -> str:
        width = media_format.get('width')
        height = media_format.get('height')
        if isinstance(width, int) and isinstance(height, int):
            selected = f'{selector}[width={width}][height={height}]'
        elif isinstance(height, int):
            selected = f'{selector}[height={height}]'
        else:
            selected = selector
        # When several codecs share these dimensions, pin the analysed one so the
        # downloaded file matches the codec (and size estimate) shown to the user.
        same_size = [
            item for item in pool
            if item.get('width') == width and item.get('height') == height
        ]
        family = YtDlpProvider._codec_family(media_format)
        if family and len({YtDlpProvider._codec_family(item) for item in same_size}) > 1:
            selected += f'[vcodec^={family}]'
        return f'{selected}[ext=mp4]'

    @staticmethod
    def _to_media_format(
        video_format: dict[str, Any],
        output_format: str,
        quality: str,
        plan: _YtDlpPlan,
        audio_format: dict[str, Any] | None = None,
    ) -> MediaFormat:
        # Only report a size when every stream's size is known; a partial sum would
        # understate the download and defeat the pre-download size check.
        sizes = [YtDlpProvider._known_size(video_format)]
        if audio_format is not None:
            sizes.append(YtDlpProvider._known_size(audio_format))
        filesize = sum(sizes) if all(size is not None for size in sizes) else None
        width = video_format.get('width')
        height = video_format.get('height')
        resolution = (
            f'{width}x{height}'
            if isinstance(width, int) and isinstance(height, int)
            else f'{height}p' if isinstance(height, int) else None
        )
        return MediaFormat(
            format=output_format,
            quality=quality,
            extension='.m4a' if output_format == 'm4a' else '.mp4',
            resolution=resolution,
            filesize=filesize,
            video_codec=(
                video_format.get('vcodec')
                if isinstance(video_format.get('vcodec'), str)
                else None
            ),
            audio_codec=(
                (audio_format or video_format).get('acodec')
                if isinstance((audio_format or video_format).get('acodec'), str)
                else None
            ),
            requires_merge=plan.requires_ffmpeg,
            provider_data=plan,
        )

    @staticmethod
    def _cleanup_output(destination: Path) -> None:
        for path in destination.parent.glob(f'{destination.stem}.*'):
            if path.is_file() or path.is_symlink():
                path.unlink(missing_ok=True)

    @staticmethod
    def _map_download_error(error: Exception) -> Exception:
        message = str(error).lower()
        if 'ffmpeg' in message and ('not found' in message or 'not installed' in message):
            return FFmpegUnavailable('FFmpeg is required for this video/audio operation.')
        if 'postprocessing' in message or 'ffmpeg' in message or 'merg' in message:
            return MediaMergeFailed('FFmpeg could not merge the video and audio streams.')
        if 'max-filesize' in message or 'maximum file size' in message or 'size limit' in message:
            return DownloadSizeExceeded(settings.download_max_bytes)
        if 'timed out' in message or 'timeout' in message:
            return DownloadTimeout('The media provider timed out.')
        if 'http error 429' in message or 'too many requests' in message:
            return ProviderRateLimited(
                'The media host is rate-limiting downloads. Wait a few minutes and try again.'
            )
        if 'http error 403' in message or 'forbidden' in message:
            return ProviderAccessDenied(
                'The media host refused the download (HTTP 403). Updating yt-dlp often '
                'fixes this; otherwise the media may be restricted.'
            )
        if any(
            term in message
            for term in (
                'failed to resolve',
                'name or service not known',
                'nodename nor servname',
                'getaddrinfo failed',
                'non-public network addresses',
            )
        ):
            return ProviderUnavailable('Media host could not be resolved.')
        if any(
            term in message
            for term in (
                'connection reset',
                'connection aborted',
                'connection broken',
                'incompleteread',
                'incomplete read',
                'remote end closed',
                'did not get any data blocks',
            )
        ):
            return DownloadInterrupted('The media provider interrupted the download.')
        if any(
            term in message
            for term in (
                'private video',
                'sign in',
                'login required',
                'age-restricted',
                'members-only',
            )
        ):
            return MediaNotDownloadable('This media is unavailable or requires authentication.')
        if 'requested format is not available' in message:
            return RequestedQualityUnavailable('Requested quality is not available for this media.')
        if 'unsupported url' in message or 'no suitable extractor' in message:
            return UnsupportedPlatform()
        return ProviderUnavailable('The media provider is temporarily unavailable.')