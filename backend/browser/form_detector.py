from typing import Any


async def detect_form_fields(page) -> list[dict[str, Any]]:
    fields = await page.locator("input, textarea, select").evaluate_all(
        """els => els.map((el, index) => {
            const label = el.labels && el.labels.length
                ? Array.from(el.labels).map(item => item.innerText).join(' ').trim()
                : '';
            const nearby = el.closest('label')?.innerText || '';
            return {
                index,
                tag: el.tagName.toLowerCase(),
                type: (el.type || '').toLowerCase(),
                name: el.name || '',
                id: el.id || '',
                label: label || nearby || el.getAttribute('aria-label') || '',
                placeholder: el.getAttribute('placeholder') || '',
                required: Boolean(el.required || el.getAttribute('aria-required') === 'true'),
                disabled: Boolean(el.disabled),
                value: el.value || '',
                options: el.tagName === 'SELECT'
                    ? Array.from(el.options).map(option => option.text.trim()).filter(Boolean)
                    : []
            };
        })"""
    )
    return fields
