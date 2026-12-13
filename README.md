# CraftTools ZL

Telegram bot + Telegram Mini App для STALZONE. Вводите реквизиты только в локальный `.env`.

```bash
pip install -r requirements.txt
python app.py
```

Скопируйте `.env.example` в `.env`. Для Mini App укажите публичный HTTPS-адрес в `WEB_URL`. При первом запуске каталог загружается из EXBO-Studio/stalzone-database. Пресеты хранятся в SQLite. Рыночная стоимость вычисляется по истории продаж (медиана за единицу, 50 записей), не по текущему предложению. Рецепты вводятся вручную. API и Telegram в реальном окружении не тестировались.
