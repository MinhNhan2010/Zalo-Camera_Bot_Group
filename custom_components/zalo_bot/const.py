"""Constants for the Zalo Camera Bot integration."""

from __future__ import annotations

DOMAIN = "zalo_bot"

API_BASE_URL = "https://bot-api.zaloplatforms.com"
DEFAULT_TIMEOUT = 15
DEFAULT_POLL_TIMEOUT = 25
MAX_TEXT_LENGTH = 2000

MAX_PHOTO_URL_BYTES = 2 * 1024 * 1024
MAX_PHOTO_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_FILE_URL_BYTES = 20 * 1024 * 1024
MAX_FILE_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_FILE_NAME_LENGTH = 255

SECRET_TOKEN_MIN_LEN = 8
SECRET_TOKEN_MAX_LEN = 256
WEBHOOK_SECRET_HEADER = "X-Bot-Api-Secret-Token"

CONF_BOT_TOKEN = "bot_token"
CONF_CHAT_ID = "chat_id"
CONF_PARSE_MODE = "parse_mode"
CONF_NAME = "name"
CONF_MODE = "mode"
CONF_ENABLE_POLLING = "enable_polling"
CONF_WEBHOOK_URL = "webhook_url"
CONF_WEBHOOK_SECRET = "webhook_secret"
CONF_ENABLE_CAMERA_COMMANDS = "enable_camera_commands"
CONF_COOLDOWN_SECONDS = "cooldown_seconds"
CONF_VISION_API_KEY = "vision_api_key"
CONF_VISION_BASE_URL = "vision_base_url"
CONF_VISION_MODEL = "vision_model"

DEFAULT_VISION_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
DEFAULT_VISION_MODEL = "gemini-3.6-flash"

MODE_POLLING = "polling"
MODE_WEBHOOK = "webhook"
VALID_MODES = [MODE_POLLING, MODE_WEBHOOK]

EVENT_ZALO_BOT_MESSAGE = "zalo_bot_message"

PARSE_MODE_NONE = ""
PARSE_MODE_MARKDOWN = "markdown"
PARSE_MODE_HTML = "html"
VALID_PARSE_MODES = [PARSE_MODE_NONE, PARSE_MODE_MARKDOWN, PARSE_MODE_HTML]

ALERT_LEVEL_NONE = ""
ALERT_LEVEL_CRITICAL = "critical"
ALERT_LEVEL_WARNING = "warning"
ALERT_LEVEL_NOTICE = "notice"
ALERT_LEVEL_INFO = "info"
ALERT_LEVEL_OK = "ok"
VALID_ALERT_LEVELS = [
    ALERT_LEVEL_NONE,
    ALERT_LEVEL_CRITICAL,
    ALERT_LEVEL_WARNING,
    ALERT_LEVEL_NOTICE,
    ALERT_LEVEL_INFO,
    ALERT_LEVEL_OK,
]

ATTR_CHAT_ID = "chat_id"
ATTR_MESSAGE = "message"
ATTR_TITLE = "title"
ATTR_PARSE_MODE = "parse_mode"
ATTR_ALERT_LEVEL = "alert_level"
ATTR_PHOTO = "photo"
ATTR_FILE = "file"
ATTR_FILE_NAME = "file_name"
ATTR_CAPTION = "caption"
ATTR_CAMERA_ENTITY_ID = "entity_id"
ATTR_CAMERA_ENTITY_IDS = "entity_ids"
ATTR_QUESTION = "question"
ATTR_ACTION = "action"
ATTR_SEND_CHAT_ACTION = "send_chat_action"
ATTR_COOLDOWN_SECONDS = "cooldown_seconds"
ATTR_FORCE_UPLOAD = "force_upload"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_TIMEOUT = "timeout"
ATTR_OFFSET = "offset"
ATTR_URL = "url"
ATTR_SECRET_TOKEN = "secret_token"

SERVICE_SEND_MESSAGE = "send_message"
SERVICE_SEND_PHOTO = "send_photo"
SERVICE_SEND_FILE = "send_file"
SERVICE_SEND_CAMERA_SNAPSHOT = "send_camera_snapshot"
SERVICE_SEND_CAMERA_COLLAGE = "send_camera_collage"
SERVICE_ASK_CAMERA = "ask_camera"
SERVICE_SEND_CHAT_ACTION = "send_chat_action"
SERVICE_GET_UPDATES = "get_updates"
SERVICE_SET_WEBHOOK = "set_webhook"
SERVICE_DELETE_WEBHOOK = "delete_webhook"

ALLOWED_FILE_EXTENSIONS = frozenset(
    {
        ".pdf",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".ppt",
        ".pptx",
        ".odt",
        ".ods",
        ".odp",
        ".rtf",
        ".txt",
        ".csv",
        ".zip",
        ".rar",
        ".7z",
        ".gz",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".mp3",
        ".m4a",
        ".aac",
        ".wav",
        ".mp4",
        ".mov",
    }
)

DATA_COORDINATORS = "coordinators"
DATA_ENTRIES = "entries"
