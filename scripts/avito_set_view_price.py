"""Установка кэпа цены просмотра (CPV) для карточек Авито.

Механика: страница объявления -> «Поднять просмотры» -> панель «Настройте
цену просмотра» -> режим «Вручную» -> поле цены -> сохранить -> пропустить
апсейл допуслуг («Продолжить без услуг»).

Использование: .venv/bin/python scripts/avito_set_view_price.py <id> <цена> [id2 цена2 ...]
URL-карта: /tmp/wave1_urls.json (id -> путь слага). Ограничения: ставка применяется
до 4ч; не более 5-7 карточек за подход; не работать ночью (IP-блоки).
"""
import json
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

URLS = json.load(open('/tmp/wave1_urls.json')) if Path('/tmp/wave1_urls.json').exists() else {}


def listing_url(avito_id: str) -> str:
    if avito_id in URLS:
        return "https://www.avito.ru" + URLS[avito_id]
    raise SystemExit(f"нет URL для {avito_id}, добавь в /tmp/wave1_urls.json")


def set_price(page, avito_id: str, price: str) -> bool:
    page.goto(listing_url(avito_id), wait_until="domcontentloaded", timeout=60000)
    time.sleep(6)
    page.get_by_text("Поднять просмотры").first.click()
    time.sleep(6)
    try:
        page.get_by_text("Вручную").first.click()
        time.sleep(2)
    except Exception:
        pass
    filled = False
    for el in page.query_selector_all("input"):
        val = (el.get_attribute("value") or el.input_value() or "").strip()
        if val.endswith("₽") or val.replace(" ", "").replace("₽", "").isdigit():
            el.click()
            el.fill(price)
            filled = True
            break
    if not filled:
        print(f"— {avito_id}: поле цены не найдено")
        return False
    time.sleep(2)
    saved = False
    for name in ["Сохранить", "Применить", "Готово", "Сохранить изменения"]:
        btn = page.get_by_role("button", name=name)
        if btn.count():
            btn.first.scroll_into_view_if_needed()
            time.sleep(0.5)
            btn.first.click()
            time.sleep(6)
            saved = True
            break
    # апсейл-страница допуслуг (цвет/XL/рассылка) — всегда «Продолжить без услуг»
    time.sleep(3)
    skip = page.get_by_text("Продолжить без услуг")
    if skip.count():
        skip.first.click()
        time.sleep(5)
        saved = True
    print(f"{'✅' if saved else '⚠'} {avito_id}: кэп {price} ₽ {'сохранён' if saved else 'проверить вручную'}")
    return saved


def main() -> int:
    args = sys.argv[1:]
    if len(args) < 2:
        raise SystemExit(__doc__)
    pairs = list(zip(args[::2], args[1::2]))
    with sync_playwright() as p:
        b = p.chromium.connect_over_cdp("http://localhost:9222")
        page = b.contexts[0].pages[0]
        for avito_id, price in pairs[:7]:
            try:
                set_price(page, avito_id, price)
            except Exception as e:
                print(f"ERR {avito_id}: {str(e)[:80]}")
            time.sleep(5)
    return 0


if __name__ == "__main__":
    sys.exit(main())
