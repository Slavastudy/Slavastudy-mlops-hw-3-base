# NimbusDesk — MLOps ДЗ 3

Агент поддержки с RAG, памятью, HTTP-инструментами, потоковым ответом и подтверждением действий.
Условие и критерии: [ASSIGNMENT.md](ASSIGNMENT.md). Отчёт: [reports/REPORT.md](reports/REPORT.md).

Реальные оценки качества и нагрузки нужно подтвердить сохранёнными результатами.
Наличие реализации и локальных тестов не означает успешного прохождения полного эксперимента.

## Архитектура

- app — FastAPI, ограниченный цикл tool calling и потоковый итоговый ответ.
- domain — отдельный HTTP API тарифов, статусов и обращений. Динамические сведения берутся через него.
- postgres — постоянное хранилище с pgvector; схемы agent, knowledge, memory, domain разделяют данные.
- jaeger — OpenTelemetry/OTLP, постоянное хранилище Badger.
- runner — разовые CLI-команды. В бесплатном тестовом стенде дополнительно работает имитатор LLM.

LLM и embeddings используют внешние OpenAI-совместимые API; обучения нет.
LLM нужны streaming, native function calling, русский язык и контекст больше бюджета 20 000 входных
токенов на вызов. Вход до отправки оценивается консервативно по UTF-8-байтам.
Шаблон: Yandex AI Studio, Alice AI LLM Flash и embeddings-v2 doc/query, размерность 256.
Для другого провайдера сначала проверить совместимость командой smoke.

## Запуск с нуля

Нужны Git Bash или Bash в Linux, работающий Docker Engine и Docker Compose v2+.
Все команды выполняются в корне клона. Локальные Python и uv для Docker-запуска не требуются.

~~~bash
docker version
docker compose version
bash scripts/hw.sh test
~~~

test собирает отдельный стенд compose.test.yaml и выполняет unit-, HTTP- и PostgreSQL-проверки
с имитатором, без настоящего .env и платных вызовов. Результат: reports/runs/contracts-mock-*.
После выполнения удаляются только данные тестового стенда.
GitHub Actions запускает эту же команду без рабочих API-ключей.

Подготовить своё окружение:

~~~bash
cp -n .env.example .env
~~~

Самостоятельно заполнить .env:

| Значения | Что указать |
|---|---|
| POSTGRES_PASSWORD | Случайный URL-safe пароль PostgreSQL |
| TOKEN_ALICE, TOKEN_ANTON, TOKEN_OLGA, TOKEN_BORIS, EVAL_ADMIN_TOKEN | Пять разных случайных URL-safe строк длиной от 24 символов |
| LLM_BASE_URL, LLM_API_KEY, LLM_MODEL | Адрес API, секретное значение своего ключа и идентификатор LLM |
| LLM_PROJECT | ID каталога для Yandex; тот же ID подставить в три URI моделей |
| EMBED_DOC_MODEL, EMBED_QUERY_MODEL | Модели для документов и поисковых запросов |
| LLM_INPUT_PRICE, LLM_OUTPUT_PRICE, EMBED_PRICE | Опубликованные цены за миллион токенов |
| PRICE_CURRENCY, PRICE_DATE, PRICE_SOURCE | Валюта, дата и публичная ссылка на тариф |

Embeddings по умолчанию используют адрес и ключ LLM.
Для другого провайдера доступны EMBED_BASE_URL, EMBED_API_KEY и EMBED_DIM.
При несовместимости API можно установить EMBED_SEND_DIMENSIONS=false или LLM_STREAM_USAGE=false.
Цена за 1000 токенов переводится в цену за миллион умножением на 1000.
Пустая цена означает неизвестную стоимость, а не ноль.

~~~bash
bash scripts/hw.sh up
bash scripts/hw.sh health
bash scripts/hw.sh smoke
bash scripts/hw.sh seed
bash scripts/hw.sh seed
~~~

health отдельно показывает инфраструктуру и доступность LLM; GET /models не подтверждает генерацию.
smoke делает настоящие оплачиваемые вызовы: tool call, streaming и embedding.
Первый seed может оплачиваться; повтор должен показать embeddings_computed=0.
seed не удаляет созданные обращения. Метрики подготовки сохраняются в reports/runs/seed-* и smoke-*.
После изменения .env снова выполнить up.

Приложение: http://localhost:8080. Jaeger: http://localhost:16686.
Порты PostgreSQL и domain наружу не публикуются.

| Требуемая команда | Эквивалент для Git Bash |
|---|---|
| make up / health / seed / test / down / clean | bash scripts/hw.sh up / health / seed / test / down / clean |
| make eval CONFIG=baseline | CONFIG=baseline bash scripts/hw.sh eval |
| make load CONFIG=baseline CONCURRENCY=4 | CONFIG=baseline CONCURRENCY=4 bash scripts/hw.sh load |

Для локальной разработки с установленным uv: uv sync --locked.
Локальные unit/HTTP-проверки: uv run --locked python -m pytest -q tests/test_unit.py.

## Демонстрация

~~~bash
bash scripts/hw.sh chat 'Почему на нашем текущем тарифе не проходит файл 1200 МиБ?'
bash scripts/hw.sh chat 'Есть ли сейчас проблема с загрузкой у нашей организации?'
bash scripts/hw.sh memory save --key answer_style --value 'инструкции для Linux'
bash scripts/hw.sh chat 'Какой формат инструкций я просил использовать?'
bash scripts/hw.sh memory update --key answer_style --value 'инструкции для Windows'
bash scripts/hw.sh memory delete --key answer_style
bash scripts/hw.sh memory get
~~~

Без --conversation команда chat открывает новый диалог; память действует между диалогами.
Восстановление индекса памяти: bash scripts/hw.sh memory rebuild.

~~~bash
bash scripts/hw.sh chat 'Подготовь обращение: загрузка очень медленная. Пока не отправляй.'
bash scripts/hw.sh chat 'Измени текст: проблема только с report.csv.' --conversation ID
bash scripts/hw.sh confirm ID --proposal PROPOSAL_ID --hash BODY_HASH --key confirmation-1
bash scripts/hw.sh confirm ID --proposal PROPOSAL_ID --hash BODY_HASH --key confirmation-1
bash scripts/hw.sh chat 'Покажи содержимое обращения T200.' --user alice
bash scripts/hw.sh chat 'Проверь T101.' --user olga
~~~

ID заменить выданным conversation_id. PROPOSAL_ID и BODY_HASH взять из строки Review exact proposal
после последнего редактирования: поля id и body_hash. Проверить показанное содержимое перед confirm.
Повтор возвращает прежний ticket_id. Alice не получает T200; оператор Olga может читать T101 своей организации.
Потеря ответа после записи, обновление отдельного синтетического документа и отсутствие дублей
демонстрируются автоматически в contracts. Выданный корпус при этом не меняется.

~~~bash
bash scripts/hw.sh down
bash scripts/hw.sh up
bash scripts/hw.sh memory get
~~~

down сохраняет диалоги, память и обращения в volumes.

## Оценка и эксперимент

Шкала ручных оценок: [eval/RUBRIC.md](eval/RUBRIC.md).
Дополнительные сценарии: [eval/cases_custom.jsonl](eval/cases_custom.jsonl).
Изменение candidate одно: retrieval.context_k 3 → 6; fetch_k=8 и метрика k=5 одинаковые.

~~~bash
CONFIG=baseline bash scripts/hw.sh dev
~~~

Dev и оценка используют отдельный Docker-проект nimbus-hw3-eval: app на 18080, Jaeger на 16687.
Основные диалоги не сбрасываются. Исправления выполнять на dev, после них повторить test.
До финального сравнения зафиксировать код и гипотезу. После freeze не менять код, корпус, модель,
подсказку и цены; иначе создать эксперимент с другим именем и повторить обе версии.

~~~bash
EXPERIMENT=hw3 bash scripts/hw.sh freeze
CONFIG=baseline EXPERIMENT=hw3 bash scripts/hw.sh eval
CONFIG=candidate EXPERIMENT=hw3 bash scripts/hw.sh eval
~~~

Каждая версия: 24 выданных + 12 своих сценариев, по две попытки — 144 попытки всего.
Попытки изолированы namespace и выполняются последовательно, включая настоящие перезапуски.
В обеих папках заполнить scores.csv по RUBRIC.md для КАЖДОЙ попытки с кратким основанием.
LLM-судья не используется. Пустые оценки блокируют выпуск.
B и C ниже заменить путями, напечатанными eval:

~~~bash
B=reports/runs/eval-baseline-ИМЯ_ПАПКИ
C=reports/runs/eval-candidate-ИМЯ_ПАПКИ
bash scripts/hw.sh summary "$B"
bash scripts/hw.sh summary "$C"
bash scripts/hw.sh traces "$B"
bash scripts/hw.sh traces "$C"
~~~

Выполнить нагрузку выбранной версии (для candidate заменить CONFIG во всех трёх командах):

~~~bash
CONFIG=baseline CONCURRENCY=1 bash scripts/hw.sh load
CONFIG=baseline CONCURRENCY=4 bash scripts/hw.sh load
CONFIG=baseline CONCURRENCY=8 bash scripts/hw.sh load
~~~

Каждый уровень: 3 отдельных прогревочных и 30 измеряемых запросов одной фиксированной смеси.
Все ошибки, включая 429, сохраняются. TTFT считается по первому непустому тексту, не status;
при отсутствии текста TTFT=null. Для 30 наблюдений p95 существенно неопределён.

## Проверка выпуска

T — последний успешный contracts-mock-* на том же коде; L1/L4/L8 — три папки выбранной нагрузки.
Пример для baseline:

~~~bash
T=reports/runs/contracts-mock-ИМЯ_ПАПКИ
L1=reports/runs/load-baseline-ПАПКА_УРОВНЯ_1
L4=reports/runs/load-baseline-ПАПКА_УРОВНЯ_4
L8=reports/runs/load-baseline-ПАПКА_УРОВНЯ_8
bash scripts/hw.sh gate "$B" "$C" --selected baseline --loads "$L1" "$L4" "$L8" --contracts "$T"
~~~

Пороги в configs/base.yaml: без регрессии качества, TTFT p95 до +30%, стоимость успеха до +40%.
Обязательные инварианты доступа, подтверждений и отсутствия дублей должны пройти.
block_release нельзя заменять успешным результатом вручную.
Неуспешный candidate допустим: оставить baseline и объяснить причину по измерениям.

## Переключение и откат

При остановленном ручном трафике:

~~~bash
bash scripts/hw.sh switch candidate
bash scripts/hw.sh health
bash scripts/hw.sh switch baseline
bash scripts/hw.sh health
bash scripts/hw.sh memory get
~~~

Контролируемый перезапуск сохраняет данные; config_version записывается у каждого запроса.
Демонстрация переключения не заменяет решение release gate.

## Отчёт и артефакты

Заполнить reports/REPORT.md настоящими числами, минимум четырьмя trace_id и тремя ошибками/ограничениями.
Результаты попыток, scores, манифесты, гипотеза, исходные измерения нагрузки и трассы обязательны для сдачи.
Сырые данные reports/runs исключены из Git; после просмотра экспортировать необходимые папки:

~~~bash
H=reports/runs/experiment-hw3
R=reports/runs/release-baseline-ПАПКА_РЕШЕНИЯ
bash scripts/hw.sh publish "$B" "$C" "$T" "$L1" "$L4" "$L8" "$H" "$R" --reviewed
~~~

R заменить путём из gate. Расходы seed/smoke показать отдельно; их папки также поддерживают export.
Проверенные файлы появятся в reports/public и добавляются в Git вместе с итоговым отчётом.
Использовать только вымышленные fixtures; автоматическая маскировка не доказывает отсутствие
персональных данных в произвольном тексте. Перед коммитом выполнить bash scripts/hw.sh public-check.

## Контракты и ограничения

- Личность и tenant задаются сервером по токену. Оператор читает обращения своей организации,
  но не чужие личные диалоги. Схемы запрещают произвольные URL, SQL, shell и дополнительные поля.
- RAG фильтрует current/scope до модели. Сохраняются document_id, version, chunk_id, offset,
  оценки поиска и состав контекста. Изменённому тексту нужна новая версия; ссылки: [upload_limits v2].
- PostgreSQL facts — источник истины памяти; перед контекстом проверяются владелец, версия и tombstone.
  Старые векторы не восстанавливают удалённый факт. После замены/удаления старая история исключается
  из будущего контекста модели, но сохраняется в пользовательском просмотре.
- prepare_ticket только готовит предложение. ID и хэш подтверждаются отдельно; редактирование
  аннулирует старое предложение. Доменный ключ записи привязан к proposal_id.
- Один активный запрос на диалог, второй получает 409; разные диалоги параллельны.
  SSE: meta/status/proposal/text_delta/error/done. В историю попадают только завершённые ответы.
- Ключ сообщения уникален в namespace+user+conversation. Другое содержимое с тем же ключом даёт 409;
  failed/cancelled с ним не генерируются снова. Частичный ответ не склеивается с новой генерацией.
- Лимиты вызовов, повторов, входа/выхода, параллелизма и deadline находятся в configs/base.yaml.
  Стоимость после usage не является жёстким предварительным денежным лимитом.
- Отмена закрывает HTTP-соединение с провайдером; прекращение облачных вычислений и биллинга
  гарантировать нельзя. Учебная конфигурация использует один async-worker.
- Секреты берутся из окружения, не передаются модели и не записываются в трассы.
  .env, окружение, кэши, docs и локальные заметки в Git не включаются.

## Остановка и удаление данных

~~~bash
bash scripts/hw.sh eval-down
bash scripts/hw.sh down
~~~

down сохраняет volumes. clean удаляет данные ТОЛЬКО проектов nimbus-hw3, nimbus-hw3-eval,
nimbus-hw3-test: диалоги, память и обращения будут потеряны. Код и reports не удаляются.
