"""Legacy constants, now read from mergewise.config (config.toml + the data dir). Removed with the legacy package."""
from pathlib import Path

from mergewise import config as _config

_C = _config.load()

SKILL_DIR = Path(__file__).resolve().parent  # holds scripts/ and prompt.md
DATA_DIR = _C.data_dir
DB_PATH = DATA_DIR / "legacy.sqlite"
LOG_DIR = DATA_DIR / "logs"
MEMORY_DIR = DATA_DIR / "memory"
RESULTS_DIR = DATA_DIR / "results"
PROMPTS_DIR = DATA_DIR / "prompts"

USER_ID = _C.user_id if _C.user_id is not None else 0
TICK_S = _C.tick_s
SETTLE_S = _C.settle_s
EXPANSION_LOOKBACK_S = 30 * 86400  # branch search also covers projects with an MR head seen this recently
FORCE_TTL_S = 3600  # a Review now request older than this is dropped
REVIEW_TIMEOUT_S = _C.review_timeout_s
TAB_TTL_S = 86400
PORT = _C.port
HOST = _C.host or "gitlab.example.com"

# Ticket keys that join MRs into one cross-repo set (config.toml `ticket_key_regex`).
TICKET_KEY_REGEX = _C.ticket_key_regex
