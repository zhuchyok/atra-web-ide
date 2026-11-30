"""Инфографика на обложках карточек: складское фото + плашка с оффером.

Цель: карточки «плохо привлекают внимание» → дорогие просмотры в CPA.
Обложка с оффером поднимает CTR → алгоритм снижает цену показа.

Как работает:
1. Карта карточек: статичная TOP + авто-карта из /tmp/weak_cards.json
   (id→название; категория и оффер определяются по ключевым словам названия).
2. Обложка генерируется в /tmp/covers_v2/{tid}.jpg (1920x1440, плашка снизу
   16%, Arial Black), кроп сдвигается по счётчику (антидубликат).
3. Замена: страница объявления → Редактировать → удалить первое фото →
   загрузить обложку → Сохранить. Прогресс resumable:
   logs/avito_covers2_progress.json.

Запуск: .venv/bin/python scripts/avito_infographic_covers.py [лимит]
"""
import json
import sys
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

REPO = Path(__file__).resolve().parent.parent
GOOD = Path.home() / "Downloads" / "Авито фото архив" / "годное"
PROGRESS = REPO / "logs" / "avito_covers2_progress.json"
OUT = Path("/tmp/covers_v2")

FONT_B = "/System/Library/Fonts/Supplemental/Arial Black.ttf"
FONT_R = "/System/Library/Fonts/Supplemental/Arial.ttf"

TOP = {
    "2701428520": ("skladskie_okna", "ПЛАСТИКОВЫЕ ОКНА ОТ ЗАВОДА", "Гарантия 5 лет • Рассрочка 0% • Замер бесплатно"),
    "2893384687": ("skladskie_okna", "ОКНО REHAU В СПАЛЬНЮ", "Монтаж за 1 день • Гарантия 5 лет • Свой завод"),
    "7532417101": ("skladskie_okna", "ОКНО VEKA В НАЛИЧИИ", "Со склада в Чебоксарах • Рассрочка 0% • Замер бесплатно"),
    "4237102406": ("skladskie_okna", "ПЛАСТИКОВЫЕ ОКНА ОТ ЗАВОДА", "Гарантия 5 лет • Рассрочка 0% • Без посредников"),
    "4205150584": ("dveri", "ВХОДНЫЕ ДВЕРИ ОТ ЗАВОДА", "Монтаж за 2-3 часа • Гарантия 5 лет • Рассрочка 0%"),
    "4205069116": ("skladskie_okna", "ОКНА НАПРЯМУЮ С ЗАВОДА", "Без наценок • Гарантия 5 лет • Замер бесплатно"),
    "4204995155": ("skladskie_okna", "ПЛАСТИКОВЫЕ ОКНА ОТ ЗАВОДА", "Своё производство с 2009 года • Рассрочка 0%"),
    "4173092114": ("dveri", "ВХОДНЫЕ ДВЕРИ ОТ ЗАВОДА", "Утеплённые • Гарантия 5 лет • Монтаж за 2-3 часа"),
    "4236906256": ("skladskie_okna", "ПВХ ОКНА ОТ ПРОИЗВОДИТЕЛЯ", "Гарантия 5 лет • Рассрочка 0% • Замер бесплатно"),
    "4172847347": ("dveri", "РАЗДВИЖНЫЕ ДВЕРИ ПОД КЛЮЧ", "Порталы и террасы • Гарантия 5 лет • Свой завод"),
}


def build_weak_map() -> dict:
    """Карта id→(папка, оффер, мелкий оффер) из /tmp/weak_cards.json."""
    p = Path("/tmp/weak_cards.json")
    if not p.exists():
        return {}
    out = {}
    for tid, title in json.loads(p.read_text()).items():
        tl = title.lower()
        if "двер" in tl:
            folder = "dveri"
            big = "ВХОДНЫЕ ДВЕРИ ОТ ЗАВОДА" if "входн" in tl else "ПВХ ДВЕРИ ОТ ЗАВОДА"
            small = "Монтаж за 2-3 часа • Гарантия 5 лет • Рассрочка 0%"
        elif "дом" in tl or "коттедж" in tl or "беседк" in tl or "террас" in tl:
            folder = "domy_besedki"
            big = "ОСТЕКЛЕНИЕ ДОМОВ И БЕСЕДОК"
            small = "От завода • Гарантия 5 лет • Замер бесплатно"
        else:
            folder = "skladskie_okna"
            big = "ПЛАСТИКОВЫЕ ОКНА ОТ ЗАВОДА"
            small = "Гарантия 5 лет • Рассрочка 0% • Замер бесплатно"
        out[tid] = (folder, big, small)
    return out


def load_state() -> dict:
    if PROGRESS.exists():
        return json.loads(PROGRESS.read_text())
    return {"done": [], "crop_counter": 0}


def photos_for(folder: str) -> list:
    return sorted((GOOD / folder).glob("*.jpg"))


def make_cover(tid: str, folder: str, big: str, small: str, n: int) -> Path:
    ph = photos_for(folder)
    src = ph[n % len(ph)]
    im = Image.open(src).convert("RGB")
    w, h = im.size
    target = 4 / 3
    if w / h > target:
        nw = int(h * target)
        dx = (w - nw) // 3 * (n % 3)
        im = im.crop((dx, 0, dx + nw, h))
    else:
        nh = int(w / target)
        dy = (h - nh) // 2
        im = im.crop((0, dy, w, dy + nh))
    im = im.resize((1920, 1440), Image.LANCZOS)
    d = ImageDraw.Draw(im)
    bh = int(1440 * 0.16)
    y0 = 1440 - bh
    d.rectangle((0, y0, 1920, 1440), fill=(28, 45, 90))
    f_big = ImageFont.truetype(FONT_B, 62)
    f_sm = ImageFont.truetype(FONT_R, 40)
    bbox = d.textbbox((0, 0), big, font=f_big)
    d.text(((1920 - (bbox[2] - bbox[0])) / 2, y0 + 8), big, font=f_big, fill=(255, 255, 255))
    bbox = d.textbbox((0, 0), small, font=f_sm)
    d.text(((1920 - (bbox[2] - bbox[0])) / 2, y0 + bh - 52), small, font=f_sm, fill=(255, 210, 60))
    OUT.mkdir(exist_ok=True)
    out = OUT / f"{tid}.jpg"
    im.save(out, quality=90)
    return out


def main() -> int:
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    state = load_state()
    card_map = dict(TOP)
    card_map.update(build_weak_map())
    work = [(tid, v) for tid, v in card_map.items() if tid not in state["done"]]
    print(f"К обработке: {len(work)}, лимит {limit}")
    if not work:
        return 0

    for tid, (folder, big, small) in work:
        out = make_cover(tid, folder, big, small, state["crop_counter"])
        state["crop_counter"] += 1
        print(f"🖼 {tid}: {out.name} ({out.stat().st_size // 1024} КБ)")
    PROGRESS.write_text(json.dumps(state, ensure_ascii=False, indent=1))

    from playwright.sync_api import sync_playwright
    done = 0
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp("http://localhost:9222")
        page = browser.contexts[0].pages[0]
        for tid, _ in work[:limit]:
            try:
                page.goto(f"https://www.avito.ru/items/edit/{tid}", wait_until="domcontentloaded")
                time.sleep(6)
                before = page.evaluate(
                    "document.querySelectorAll('[data-marker*=\"preview(\"]').length")
                if before == 0:
                    print(f"— {tid}: фото не видны, пропуск (без done)")
                    continue
                page.evaluate("""(() => {
                    var b = document.querySelector('[data-marker*="delete-button"]');
                    if (b) b.click();
                })()""")
                time.sleep(2.5)
                page.set_input_files('input[data-marker="add/input"]', str(OUT / f"{tid}.jpg"))
                time.sleep(7)
                save = page.locator("button").filter(has_text="Сохранить изменения").first
                save.scroll_into_view_if_needed()
                time.sleep(0.5)
                save.click()
                time.sleep(7)
                state["done"].append(tid)
                done += 1
                print(f"✅ {tid}: обложка заменена")
            except Exception as e:
                print(f"ERR {tid}: {str(e)[:70]}")
            PROGRESS.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    print(f"Итог: {done} обновлено")
    return 0


if __name__ == "__main__":
    sys.exit(main())
