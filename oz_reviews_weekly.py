#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ОТКЛЮЧЕНО (2026-12-14): отдельный архивный отчёт Ozon больше НЕ отправляется.

Почему: архив `reviews_ozon` содержит только текстовые отзывы (~4× меньше реального числа отзывов,
т.к. чистые оценки-звёзды без текста есть только в `rating_snapshots`).

Правильная схема (VPS n8n):
1. `oz_rating_snapshot.py` (n8n `sF1p9LC5ItAu5mgi`, пн 09:00 МСК + авто-добор вт–пт 09:00) снимает
   полный рейтинг-счётчик Ozon (`webReviewProductScore`, дедуп по сигнатуре) → вкладка `rating_snapshots`.
2. `wb_reviews_weekly.py` (n8n `3oxxCbBaLIT6ITQL`, ежедневно 10:05 МСК) снимает рейтинг WB и отправляет
   ОДНО объединённое сообщение «📊 Отзывы за неделю» (WB + Ozon) строго по дельте `rating_snapshots`.
"""


def main():
    print(
        "oz_reviews_weekly.py отключён (запрет неполного текстового счёта): "
        "истинный объединённый отчёт WB+Ozon по дельте rating_snapshots шлёт wb_reviews_weekly.py (n8n 3oxxCbBaLIT6ITQL), "
        "а снимок рейтинга Ozon делает oz_rating_snapshot.py (n8n sF1p9LC5ItAu5mgi).",
        flush=True,
    )


if __name__ == "__main__":
    main()
