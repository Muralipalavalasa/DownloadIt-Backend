from concurrent.futures import ThreadPoolExecutor
from typing import Protocol
from uuid import UUID

from fastapi import BackgroundTasks

from app.core.config import settings
from app.workers.download_worker import process_download_job_in_background, shutdown_requested


class DownloadJobQueue(Protocol):
    def enqueue(self, background_tasks: BackgroundTasks, download_id: UUID) -> None: ...


class InProcessDownloadJobQueue:
    """Run download jobs on a bounded thread pool inside the API process.

    Downloads can run for many minutes, so they must not occupy Starlette's shared
    request threadpool (every route here is synchronous). Jobs beyond the pool size
    wait in the executor queue and stay 'pending' until a worker is free.
    """

    def __init__(self, max_workers: int | None = None) -> None:
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers or settings.download_max_concurrent_jobs,
            thread_name_prefix='download-job',
        )

    def enqueue(self, background_tasks: BackgroundTasks, download_id: UUID) -> None:
        # Submitting from a background task hands the job over only after the
        # 201 response (and its committed job row) has been sent.
        background_tasks.add_task(self.submit, download_id)

    def submit(self, download_id: UUID) -> None:
        self._executor.submit(process_download_job_in_background, download_id)

    def shutdown(self) -> None:
        shutdown_requested.set()
        self._executor.shutdown(wait=False, cancel_futures=True)


download_job_queue: DownloadJobQueue = InProcessDownloadJobQueue()
