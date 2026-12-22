import asyncio

from backend.config import settings


class TaskQueue:
    def __init__(self) -> None:
        self._semaphore = asyncio.Semaphore(settings.max_concurrency)
        self._tasks: dict[str, asyncio.Task] = {}

    def schedule(self, application_id: str, processor) -> None:
        current = self._tasks.get(application_id)
        if current and not current.done():
            return
        task = asyncio.create_task(self._run(application_id, processor))
        self._tasks[application_id] = task
        task.add_done_callback(
            lambda completed, key=application_id: self._tasks.pop(key, None)
            if self._tasks.get(key) is completed
            else None
        )

    async def _run(self, application_id: str, processor) -> None:
        async with self._semaphore:
            await processor(application_id)

    async def wait(self) -> None:
        tasks = list(self._tasks.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()


task_queue = TaskQueue()
