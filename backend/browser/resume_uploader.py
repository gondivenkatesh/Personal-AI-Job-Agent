from pathlib import Path


async def upload_resume(page, resume_path: str | None) -> str | None:
    if not resume_path or not Path(resume_path).is_file():
        return None
    inputs = page.locator('input[type="file"]')
    count = await inputs.count()
    for index in range(count):
        locator = inputs.nth(index)
        if await locator.is_enabled():
            label = await locator.get_attribute("aria-label") or await locator.get_attribute("name") or f"resume_input_{index}"
            if any(word in label.casefold() for word in ("resume", "cv", "file", "attachment")) or count == 1:
                await locator.set_input_files(resume_path)
                return Path(resume_path).name
    return None
