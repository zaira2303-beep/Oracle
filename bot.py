import asyncio
import json
import logging
import os
import random
from datetime import date

from vkworkspace import Bot, Dispatcher, Router
from vkworkspace.exceptions import InvalidToken, VKTeamsAPIError
from vkworkspace.filters import Command
from vkworkspace.filters.state import StateFilter
from vkworkspace.fsm import FSMContext, State, StatesGroup
from vkworkspace.fsm.storage.memory import MemoryStorage
from vkworkspace.types import InputFile, Message

from predictions import PREDICTIONS

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("oracle")

IMAGES_FOLDER = "images"
USED_USERS_FILE = "used_users.json"
USED_IMAGES_FILE = "used_images.json"
USED_PREDICTIONS_FILE = "used_predictions.json"

EMOJI_POOL = ["🔮", "✨", "🌟", "🎁", "🍀", "🪄", "💫", "🌠"]
GREETING_EMOJI = EMOJI_POOL


def load_dotenv(path=".env"):
    if not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    except OSError as e:
        log.warning("Не удалось прочитать %s: %s", path, e)


def clean_env_value(value):
    value = (value or "").strip()
    while len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    return value.replace("\n", "").replace("\r", "").strip()


def build_api_url(raw):
    """vkworkspace ждёт базовый URL вместе с /bot/v1."""
    url = clean_env_value(raw) or "https://api.internal.myteam.mail.ru"
    url = url.rstrip("/")
    if url.endswith("/bot/v1"):
        return url
    if url.endswith("/botapi"):
        url = url[: -len("/botapi")]
    return url + "/bot/v1"


def today_key():
    """Текущая дата — ключ для лимита «одно предсказание в сутки»."""
    return date.today().isoformat()


def load_used_users():
    """История предсказаний вида {"<user_id>": "<дата>"}."""
    try:
        with open(USED_USERS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.warning("Не удалось прочитать %s: %s", USED_USERS_FILE, e)
        return {}

    if isinstance(data, dict):
        return {str(user_id): str(day) for user_id, day in data.items()}

    if isinstance(data, list):
        log.info(
            "Конвертирую %s из старого формата (список) в формат 'id -> дата'",
            USED_USERS_FILE,
        )
        return {str(user_id): "1970-01-01" for user_id in data}

    log.warning("Неизвестный формат %s, начинаю с пустой истории", USED_USERS_FILE)
    return {}


def save_used_users(users):
    try:
        with open(USED_USERS_FILE, "w", encoding="utf-8") as f:
            json.dump(users, f, ensure_ascii=False, indent=2, sort_keys=True)
    except OSError as e:
        log.warning("Не удалось сохранить %s: %s", USED_USERS_FILE, e)


def load_used_images():
    """История отправленных картинок: {"<user_id>": ["file1.png", ...]}."""
    try:
        with open(USED_IMAGES_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.warning("Не удалось прочитать %s: %s", USED_IMAGES_FILE, e)
        return {}

    if isinstance(data, dict):
        return {
            str(user_id): [str(name) for name in names]
            for user_id, names in data.items()
            if isinstance(names, list)
        }

    log.warning("Неизвестный формат %s, начинаю с пустой истории", USED_IMAGES_FILE)
    return {}


def save_used_images(users):
    try:
        with open(USED_IMAGES_FILE, "w", encoding="utf-8") as f:
            json.dump(users, f, ensure_ascii=False, indent=2, sort_keys=True)
    except OSError as e:
        log.warning("Не удалось сохранить %s: %s", USED_IMAGES_FILE, e)


def load_used_predictions():
    """История выданных предсказаний: {"<user_id>": [индекс, ...]}."""
    try:
        with open(USED_PREDICTIONS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.warning("Не удалось прочитать %s: %s", USED_PREDICTIONS_FILE, e)
        return {}

    if isinstance(data, dict):
        return {
            str(user_id): [int(index) for index in indexes if isinstance(index, int)]
            for user_id, indexes in data.items()
            if isinstance(indexes, list)
        }

    log.warning("Неизвестный формат %s, начинаю с пустой истории", USED_PREDICTIONS_FILE)
    return {}


def save_used_predictions(users):
    try:
        with open(USED_PREDICTIONS_FILE, "w", encoding="utf-8") as f:
            json.dump(users, f, ensure_ascii=False, indent=2, sort_keys=True)
    except OSError as e:
        log.warning("Не удалось сохранить %s: %s", USED_PREDICTIONS_FILE, e)


def daily_limit_disabled():
    """Временный флаг для теста: DISABLE_DAILY_LIMIT=1 снимает лимит «раз в сутки»."""
    return os.getenv("DISABLE_DAILY_LIMIT", "").strip().lower() in ("1", "true", "yes", "on")


def has_prediction_today(users, user_id):
    if daily_limit_disabled():
        return False
    return users.get(str(user_id)) == today_key()


def remember_prediction(users, user_id):
    users[str(user_id)] = today_key()
    save_used_users(users)


def list_images(folder_path):
    valid_extensions = (".png", ".jpg", ".jpeg", ".gif", ".webp")
    if not os.path.isdir(folder_path):
        log.warning("Папка с картинками не найдена: %s", folder_path)
        return []
    return [
        os.path.join(folder_path, name)
        for name in os.listdir(folder_path)
        if name.lower().endswith(valid_extensions)
    ]


def pick_image_for_user(images_history, user_id, folder_path):
    """Выбирает картинку, которую этот пользователь ещё не получал.

    Когда картинки заканчиваются, история пользователя сбрасывается и круг
    начинается заново, чтобы бот продолжал присылать предсказания.
    """
    all_images = list_images(folder_path)
    if not all_images:
        log.warning("В папке %s нет изображений", folder_path)
        return None

    sent = set(images_history.get(str(user_id), []))
    available = [path for path in all_images if os.path.basename(path) not in sent]
    if not available:
        log.info("Пользователь %s получил все картинки — начинаю новый круг", user_id)
        available = all_images

    return random.choice(available)


def remember_image(images_history, user_id, image_path):
    name = os.path.basename(image_path)
    sent = set(images_history.get(str(user_id), []))
    sent.add(name)
    images_history[str(user_id)] = sorted(sent)
    save_used_images(images_history)


def pick_prediction_for_user(predictions_history, user_id):
    """Выбирает предсказание, которое этот пользователь ещё не получал.

    Когда список заканчивается, история пользователя сбрасывается и круг
    начинается заново.
    """
    total = len(PREDICTIONS)
    if total == 0:
        return 0

    used = set(predictions_history.get(str(user_id), []))
    available = [index for index in range(total) if index not in used]
    if not available:
        log.info("Пользователь %s получил все предсказания — начинаю новый круг", user_id)
        available = list(range(total))

    return random.choice(available)


def remember_prediction_item(predictions_history, user_id, index):
    used = set(predictions_history.get(str(user_id), []))
    used.add(index)
    predictions_history[str(user_id)] = sorted(used)
    save_used_predictions(predictions_history)


load_dotenv()

BOT_TOKEN = clean_env_value(os.getenv("BOT_TOKEN"))
if not BOT_TOKEN:
    raise SystemExit(
        "BOT_TOKEN не задан: добавь BOT_TOKEN=<токен Метабота> в .env "
        "или передай его переменной окружения контейнера."
    )
if BOT_TOKEN == "ВАШ_ТОКЕН_БОТА" or len(BOT_TOKEN) < 20:
    raise SystemExit(
        "BOT_TOKEN выглядит как заглушка или обрезан "
        f"(длина {len(BOT_TOKEN)}, ожидается полный токен из Метабота)."
    )

BOT_API_URL = build_api_url(os.getenv("BOT_API_URL"))
used_users = load_used_users()
used_images = load_used_images()
used_predictions = load_used_predictions()

router = Router(name="oracle")


class PredictionStates(StatesGroup):
    waiting_for_number = State()


def unpack_prediction(item):
    if isinstance(item, dict):
        prediction_text = str(item.get("text", "")).strip()
        emoji = str(item.get("emoji") or "").strip()
    else:
        prediction_text = str(item).strip()
        emoji = ""

    if not emoji:
        for candidate in EMOJI_POOL:
            if prediction_text.startswith(candidate):
                emoji = candidate
                prediction_text = prediction_text[len(candidate):].strip()
                break

    return emoji or EMOJI_POOL[0], prediction_text


async def deliver_prediction(message: Message, user_id: str) -> None:
    prediction_index = pick_prediction_for_user(used_predictions, user_id)
    emoji, prediction_text = unpack_prediction(PREDICTIONS[prediction_index])

    caption = f"{emoji} {prediction_text}"
    image_path = pick_image_for_user(used_images, user_id, IMAGES_FOLDER)

    if image_path is None:
        await message.answer(caption)
    else:
        try:
            await message.answer_file(file=InputFile(image_path), caption=caption)
            remember_image(used_images, user_id, image_path)
        except Exception as e:
            log.warning("Не удалось отправить файл %s: %s", image_path, e)
            await message.answer(caption)

    remember_prediction_item(used_predictions, user_id, prediction_index)
    remember_prediction(used_users, user_id)


async def start_dialogue(message: Message, state: FSMContext, user_id: str) -> None:
    if has_prediction_today(used_users, user_id):
        await message.answer(
            "🔮 Ты уже получил предсказание сегодня. "
            "Судьба откроет новые тайны завтра — возвращайся!"
        )
        return

    emoji = random.choice(GREETING_EMOJI)
    await state.set_state(PredictionStates.waiting_for_number)
    await message.answer(
        f"{emoji} Привет! Я — древний оракул. "
        "Загадай любое число от 1 до 100, и я приоткрою завесу твоего будущего. ✨"
    )


@router.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext) -> None:
    user_id = message.from_user.user_id if message.from_user else message.chat.chat_id
    log.info("/start от %s (chat_id=%s)", user_id, message.chat.chat_id)
    await start_dialogue(message, state, user_id)


@router.message(StateFilter(PredictionStates.waiting_for_number))
async def process_number(message: Message, state: FSMContext) -> None:
    user_id = message.from_user.user_id if message.from_user else message.chat.chat_id
    text = (message.text or "").strip()

    if has_prediction_today(used_users, user_id):
        await message.answer(
            "🔮 Ты уже получил предсказание сегодня. Возвращайся завтра."
        )
        return

    try:
        number = int(text)
        if not 1 <= number <= 100:
            raise ValueError
    except ValueError:
        await message.answer("🔮 Пожалуйста, введи число от 1 до 100.")
        return

    await deliver_prediction(message, user_id)
    await state.clear()


@router.message(StateFilter(None))
async def first_contact(message: Message, state: FSMContext) -> None:
    """Любое первое сообщение пользователя запускает диалог — /start не обязателен."""
    user_id = message.from_user.user_id if message.from_user else message.chat.chat_id
    text = (message.text or "").strip()

    if text.isdigit():
        number = int(text)
        if 1 <= number <= 100:
            if not has_prediction_today(used_users, user_id):
                log.info("Первое сообщение числом %s от %s — сразу выдаю предсказание", text, user_id)
                await deliver_prediction(message, user_id)
                return
            await start_dialogue(message, state, user_id)
            return

        await state.set_state(PredictionStates.waiting_for_number)
        await message.answer("🔮 Пожалуйста, введи число от 1 до 100.")
        return

    await start_dialogue(message, state, user_id)


@router.error()
async def on_error(event, error: Exception) -> None:
    log.exception("Ошибка обработки события: %s", error)


async def main():
    bot = Bot(token=BOT_TOKEN, api_url=BOT_API_URL)
    dp = Dispatcher(storage=MemoryStorage(), session_timeout=3600)
    dp.include_router(router)

    @dp.on_startup
    async def on_startup():
        log.info("Бот запущен")
        log.info("Сервер: %s, токен: длина %d, начинается на %s…",
                 BOT_API_URL, len(BOT_TOKEN), BOT_TOKEN[:4])
        try:
            me = await bot.get_me()
        except (InvalidToken, VKTeamsAPIError) as e:
            log.error(
                "Сервер %s отклонил токен: %s\n"
                "Проверь: 1) это токен именно этого бота; 2) бот создан на том же сервере "
                "(BOT_API_URL); 3) токен не отозван и скопирован без кавычек и переносов.",
                BOT_API_URL, e,
            )
            raise SystemExit(1) from e
        log.info("Подключён как %s (%s)", me.nick, me.user_id)
        log.info("Ожидание сообщений")

    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit) as e:
        log.error("Остановка: %s", e)
