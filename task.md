# CalorieTrack — структура проєкту (варіант 7)

Хмарна ІС обліку спожитих калорій. Усі наступні лаби будуються на цій моделі. Нові рішення розширюють її, а не переписують.

## 1. Домен

Користувач веде щоденник харчування. Він знаходить продукт за назвою чи штрихкодом і вказує порцію. Система рахує ккал і БЖВ, порівнює їх з добовою нормою, будує тренди й надсилає нагадування.

**Ключові сценарії:**
- реєстрація та антропометрія (вага, зріст, вік, стать, рівень активності);
- ціль (схуднути / утримати / набрати) → добова норма ккал і БЖВ;
- пошук продукту, імпорт за штрихкодом з Open Food Facts, власні продукти й рецепти;
- записи в щоденник за прийомами їжі, добовий підсумок;
- сповіщення про перевищення норми, нагадування про прийом їжі;
- тижневі та місячні звіти, графік ваги й калорій.

**Актори:** Користувач, Адміністратор каталогу, Планувальник (cron), Open Food Facts API, провайдер push/e-mail (FCM/SMTP).

## 2. Bounded contexts (6)

| Контекст | Піддомен | Відповідальність |
|---|---|---|
| Identity & Profile | generic | реєстрація, auth (JWT), антропометрія, часовий пояс |
| Nutrition Goals | supporting | ціль, записи ваги, розрахунок DailyTarget |
| Food Catalog | supporting | продукти, рецепти, пошук, імпорт за штрихкодом |
| Food Diary | **core** | щоденник, прийоми їжі, добові підсумки, контроль ліміту |
| Analytics | supporting | тренди, тижневі/місячні звіти (read model) |
| Notifications | generic | нагадування, push, e-mail |

Ключова межа: «продукт» у Catalog — живий агрегат `Product`, у Diary — незмінний `FoodSnapshot`.

## 3. Context map

| Upstream | Downstream | Шаблон | Реалізація |
|---|---|---|---|
| Identity | Goals, Diary | OHS + Conformist | JWT з UserId; `UserRegistered`, `BodyMetricsUpdated` |
| Goals | Diary | Customer-Supplier | `DailyTargetRecalculated` → `CalorieLimit` |
| Catalog | Diary | OHS / Published Language | `GET /products/{id}` → `FoodSnapshot` |
| Open Food Facts | Catalog | ACL | `OpenFoodFactsTranslator` |
| Diary | Analytics, Notifications | Conformist (published events) | `FoodEntryAdded`, `DailyLimitExceeded` через брокер |
| Analytics | Notifications | Customer-Supplier | `WeeklyReportGenerated` |
| FCM / SMTP | Notifications | ACL | `NotificationSender` |

## 4. Тактична модель

### Food Diary (core)
- **Агрегат:** `DailyDiary` (id = UserId + DiaryDate) → `Meal` → `FoodEntry`
- **VO:** `DiaryDate`, `MealType {BREAKFAST, LUNCH, DINNER, SNACK}`, `Portion` (кількість > 0 + одиниця), `NutritionFacts` (додавання, масштабування), `FoodSnapshot`, `CalorieLimit`
- **Domain service:** `NutritionCalculator` (Portion × NutritionPer100g → NutritionFacts)
- **Factory:** `FoodEntryFactory`
- **Repository:** `DailyDiaryRepository` — `get(userId, date)`, `save(diary)`
- **Події:** `FoodEntryAdded`, `FoodEntryRemoved`, `DailyLimitExceeded` (через outbox)
- **Інваріанти:** один щоденник на (UserId, дата); totals = Σ NutritionFacts усіх FoodEntry; `DailyLimitExceeded` публікується один раз на добу, коли totals.kcal уперше перевищує CalorieLimit

### Food Catalog
- **Агрегати:** `Product`, `Recipe` (→ `Ingredient` = ProductId + Portion)
- **VO:** `NutritionPer100g` (усі ≥ 0), `Barcode` (EAN-13 / UPC-A + контрольна цифра), `ServingSize`, `ProductSource {SYSTEM, USER, OPEN_FOOD_FACTS}`
- **ACL:** `OpenFoodFactsTranslator`
- **Repository:** `ProductRepository` — `getById`, `findByBarcode`, `search(text)`
- **Події:** `ProductCreated`, `ProductImported`, `ProductUpdated`

### Nutrition Goals
- **Агрегат:** `NutritionGoal` → `WeightRecord`
- **VO:** `BodyMetrics`, `ActivityLevel` (1.2 … 1.9), `GoalType {LOSE, MAINTAIN, GAIN}` + темп (кг/тиждень), `DailyTarget`
- **Domain service:** `TdeeCalculator` (BMR Міффліна–Сан Жеора × ActivityLevel ± дефіцит/профіцит)
- **Події:** `GoalSet`, `DailyTargetRecalculated`, `WeightRecorded`

**Правило:** агрегат зберігається цілком через свій репозиторій; між агрегатами — лише посилання за ID.

### Ubiquitous Language

| Термін | В коді |
|---|---|
| Щоденник дня | `DailyDiary` |
| Прийом їжі | `Meal` |
| Запис про їжу | `FoodEntry` |
| Продукт | `Product` |
| Рецепт | `Recipe` |
| Порція | `Portion` |
| Харчова цінність (БЖВ) | `NutritionFacts` |
| Добова норма | `DailyTarget` |
| Ліміт калорій | `CalorieLimit` |
| Перевищення норми | `DailyLimitExceeded` |
| Ціль | `NutritionGoal` |
| Антропометрія | `BodyMetrics` |
| Знімок продукту | `FoodSnapshot` |

## 5. Сервіси

Один контекст = один сервіс = своя БД. Бекенд — FastAPI.

| Сервіс | БД | API | ↑ публікує / ↓ споживає |
|---|---|---|---|
| identity-service | PostgreSQL | `POST /auth/register`, `POST /auth/login`, `PUT /profile` | ↑ UserRegistered, BodyMetricsUpdated |
| goals-service | PostgreSQL | `PUT /goal`, `POST /weight`, `GET /target` | ↑ GoalSet, DailyTargetRecalculated, WeightRecorded; ↓ BodyMetricsUpdated |
| catalog-service | PostgreSQL (full-text) + Redis | `GET /products?q=`, `GET /products/barcode/{code}`, `POST /recipes` | — (синхронний OHS) |
| diary-service | PostgreSQL | `GET /diary/{date}`, `POST /diary/{date}/entries`, `DELETE /entries/{id}` | ↑ FoodEntryAdded, FoodEntryRemoved, DailyLimitExceeded; ↓ DailyTargetRecalculated, UserRegistered |
| analytics-service | TimescaleDB | `GET /stats/daily`, `GET /reports/weekly` | ↑ WeeklyReportGenerated; ↓ FoodEntry*, WeightRecorded |
| notification-service | Redis + cron | `PUT /notification-settings` (без публічного трафіку) | ↓ DailyLimitExceeded, WeeklyReportGenerated |

## 6. Взаємодія

- Синхронний виклик лише один: **Diary → Catalog** (timeout 2 с, retry, circuit breaker). Якщо Catalog недоступний — 503; для «недавніх» продуктів працює локальний кеш `FoodSnapshot`.
- Усе інше йде асинхронно через **RabbitMQ** (topic exchange) + **Transactional Outbox**.
- Сценарій «Додати запис»:
  `SPA → Gateway (JWT) → Diary → GET Catalog /products/{id} → addEntry() → save diary + outbox (1 транзакція) → 201 → outbox relay → FoodEntryAdded / DailyLimitExceeded → Analytics, Notification → push (FCM)`
- Eventual consistency: `CalorieLimit` у щоденнику та аналітика оновлюються із затримкою.

## 7. Інфраструктура

- React SPA (web, PWA) → API Gateway (Traefik: TLS, JWT-перевірка, rate limit, маршрутизація)
- RabbitMQ, Redis, об'єктне сховище + CDN для статики SPA
- Docker → Kubernetes (dev: docker compose), CI/CD — GitHub Actions
- Observability: Prometheus + Grafana + Loki
- Секрети — Kubernetes Secrets

## 8. Архітектурні принципи

- Database per service, без спільних таблиць.
- Гексагональна архітектура: домен залежить від абстракцій (`Repository`, `ProductProvider`), інфраструктура їх реалізує.
- Зовнішні системи — тільки через ACL.
- Відмова Analytics чи Notifications не блокує запис у щоденник (події чекають у брокері).
- Стратегія: почати з модульного моноліту з тими самими контекстами й подіями, першими виносити Catalog і Analytics.
