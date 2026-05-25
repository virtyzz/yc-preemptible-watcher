# Yandex Cloud preemptible VM watcher

Этот сервис запускается в отдельном Docker-контейнере и следит за состоянием одной VM в Yandex Cloud. Если инстанс уходит в `STOPPED`, watcher сразу вызывает `Instance.Start` через Compute API.

Важно: по официальной документации Yandex Cloud для `preemptible` VM не приходит maintenance/preemption-событие в metadata. Поэтому самый быстрый надежный вариант здесь не "поймать сигнал внутри VM", а держать внешний watcher и опрашивать статус через API с небольшим интервалом.

## Что делает сервис

- опрашивает `GET /compute/v1/instances/{instanceId}`
- если получает `STOPPED`, сразу шлет `POST /compute/v1/instances/{instanceId}:start`
- умеет авторизоваться:
  - через metadata token, если контейнер запущен на отдельной VM с привязанным service account
  - через `authorized key` service account JSON
- поднимает health endpoint: `http://127.0.0.1:8080/healthz`

## Когда это имеет смысл

Подход подходит, если:

- нужна максимально быстрая реакция после прерывания
- watcher живет не на самой прерываемой VM, а на отдельной постоянной ноде / VPS / домашнем сервере

Подход не подходит, если контейнер запущен на той же самой preemptible VM: вместе с ней он тоже остановится.

## Нужные права

Для service account дай как минимум роль, позволяющую читать и запускать инстанс. Практически обычно достаточно выдать сервисному аккаунту роль уровня Compute Cloud для управления VM в нужной папке. Если хочешь сделать права уже, проверь в своей политике IAM минимальный набор, покрывающий:

- чтение информации об инстансе
- запуск остановленного инстанса

## Как создать service account в панели Yandex Cloud

Ниже шаги именно через веб-консоль Yandex Cloud. Они опираются на актуальную документацию Yandex Cloud, обновленную в мае 2026 года.

### 1. Открой нужную папку

1. Зайди в `https://console.yandex.cloud/`.
2. В верхней панели нажми на селектор облака/папки.
3. Выбери ту `folder`, где находится VM, которую watcher будет поднимать.

Важно: service account создается внутри конкретной папки. Потом перенести его в другую папку нельзя.

### 2. Создай service account

1. В списке сервисов слева или через каталог сервисов открой `Identity and Access Management`.
2. В левом меню выбери `Service accounts`.
3. Нажми `Create service account`.
4. Заполни поля:
   - `Name`: например `preemptible-watcher`
   - `Description`: например `Restarts preemptible VM when it is stopped`
5. Нажми `Create`.

Замечания по имени из документации Yandex Cloud:

- имя должно быть уникальным в пределах облака
- длина: от 3 до 63 символов
- допустимы только строчные латинские буквы, цифры и дефисы
- имя должно начинаться с буквы и не должно заканчиваться дефисом

### 3. Выдай service account права на папку

Проще и обычно правильнее выдавать доступ на ту папку, где живет VM.

1. Снова переключись в нужную `folder`, если ушел в другой контекст.
2. Открой вкладку `Access bindings`.
3. Нажми `Configure access`.
4. В открывшемся окне переключись на `Service accounts`.
5. Найди созданный service account по имени, например `preemptible-watcher`.
6. Нажми `Add role`.
7. Выбери роль, которая разрешает читать и запускать VM в этой папке.
8. Нажми `Save`.

Если аккаунт уже есть в списке access bindings, можно открыть меню в его строке и добавить роль прямо там.

### 4. Создай authorized key JSON

Это нужно, если контейнер будет работать не на отдельной VM в Yandex Cloud с metadata token, а, например, на другой машине или сервере.

1. Открой `Identity and Access Management`.
2. В левом меню выбери `Service accounts`.
3. Кликни по нужному service account.
4. В верхней панели нажми `Create new key`.
5. Выбери `Create authorized key`.
6. Выбери алгоритм шифрования. Обычно подойдет значение по умолчанию.
7. При желании заполни описание ключа.
8. Нажми `Create`.
9. В появившемся окне сохрани ключ в безопасное место.

Важно:

- приватная часть ключа показывается только один раз
- Yandex Cloud не хранит приватную часть так, чтобы ты мог потом снова ее скачать
- если потеряешь файл, придется выпустить новый authorized key

Для этого проекта удобнее сохранить ключ как `sa-key.json`, затем положить его в локальную папку `secrets/`.

### 5. Что сделать с ключом в этом проекте

В папке проекта выполни:

```bash
mkdir -p secrets
```

Потом положи файл сюда:

```text
yc-preemptible-watcher/secrets/sa-key.json
```

И пропиши в `.env`:

```env
YC_AUTH_MODE=service_account_key
YC_SERVICE_ACCOUNT_KEY_FILE=/run/secrets/sa-key.json
```

### 6. Если хочешь без JSON-ключа

Можно вообще не создавать `authorized key`, если watcher будет запущен:

- на отдельной обычной VM в Yandex Cloud
- и этой VM привязан тот же service account или другой service account с нужными правами

Тогда watcher берет IAM token из metadata и в `.env` достаточно:

```env
YC_AUTH_MODE=metadata
YC_INSTANCE_ID=epdxxxxxxxxxxxxxxxxx
```

## Как привязать service account к VM для metadata-режима

Если решишь запускать watcher на отдельной непрерываемой VM внутри Yandex Cloud, service account можно привязать прямо к этой VM.

1. Открой `Compute Cloud`.
2. Перейди в `Virtual machines`.
3. Открой VM, на которой будет работать контейнер watcher.
4. Найди настройки service account VM.
5. Выбери нужный service account.
6. Сохрани изменения.

После этого внутри VM и контейнера станет доступен metadata endpoint с IAM token.

## Быстрый старт

1. Создай отдельный service account для watcher.
2. Выдай ему права на нужную VM или папку.
3. Создай authorized key JSON:

```bash
yc iam key create --service-account-name <sa-name> --output sa-key.json
```

4. Подготовь окружение:

```bash
cp .env.example .env
mkdir -p secrets
mv sa-key.json secrets/
```

5. Заполни `.env`:

```env
YC_INSTANCE_ID=epdxxxxxxxxxxxxxxxxx
YC_AUTH_MODE=service_account_key
YC_SERVICE_ACCOUNT_KEY_FILE=/run/secrets/sa-key.json
POLL_INTERVAL_SECONDS=2
REQUEST_TIMEOUT_SECONDS=5
START_ON_ERROR=true
HEALTHCHECK_PORT=8080
LOG_LEVEL=INFO
```

По умолчанию health endpoint слушает только локальный интерфейс и не доступен извне:

```env
HEALTHCHECK_HOST=127.0.0.1
```

6. Запусти контейнер:

```bash
docker compose up -d --build
```

## Альтернатива через metadata token

Если watcher крутится на отдельной обычной VM в Yandex Cloud, можно не хранить JSON-ключ, а привязать service account к этой VM и выставить:

```env
YC_AUTH_MODE=metadata
YC_INSTANCE_ID=epdxxxxxxxxxxxxxxxxx
```

Тогда IAM token будет браться из metadata:

- `http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token`

## Переменные окружения

- `YC_INSTANCE_ID`: ID отслеживаемой VM.
- `YC_AUTH_MODE`: `auto`, `metadata` или `service_account_key`.
- `YC_SERVICE_ACCOUNT_KEY_FILE`: путь к JSON-ключу внутри контейнера.
- `YC_SERVICE_ACCOUNT_KEY_JSON`: альтернатива файлу, если хочешь передать JSON строкой.
- `POLL_INTERVAL_SECONDS`: интервал опроса. По умолчанию `2`.
- `REQUEST_TIMEOUT_SECONDS`: timeout на HTTP-запросы к Yandex API. По умолчанию `5`.
- `START_ON_ERROR`: пытаться ли слать `start` и при статусе `ERROR`. По умолчанию `true`.
- `START_COOLDOWN_SECONDS`: минимальная пауза между повторными `start`-попытками. По умолчанию `20`.
- `HEALTHCHECK_HOST`: адрес, на котором слушает health endpoint. По умолчанию `127.0.0.1`.
- `HEALTHCHECK_PORT`: порт health endpoint. По умолчанию `8080`.
- `LOG_LEVEL`: уровень логирования.

## Как быстро он реагирует

Время реакции в основном складывается из:

- интервала опроса `POLL_INTERVAL_SECONDS`
- времени, за которое Yandex Cloud переведет VM в видимый статус `STOPPED`
- задержки одного API-запроса до Compute API

Если поставить `POLL_INTERVAL_SECONDS=2`, сервис обычно заметит остановку в пределах нескольких секунд после того, как статус станет доступен через API.

## Проверка

Логи:

```bash
docker compose logs -f
```

Health:

```bash
curl http://127.0.0.1:8080/healthz
```

## Дальше можно улучшить

- следить сразу за несколькими VM
- отправлять уведомления в Telegram
- экспортировать Prometheus-метрики
- добавлять backoff при сетевых ошибках
