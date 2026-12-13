"""Wake-conversation persistence for the voice pipeline.

One memory conversation backs the wake flow: get_history replays it as
OpenAI messages (the same builder the chat UI uses), save_voice_turn
appends a turn's rows. Both are best-effort — a DB failure degrades to
a stateless turn or a logged miss, never a broken audio flow.
"""

from ...database import SessionLocal
from ...logic.conversations import edit_conversation_logic
from ...logic.memory import get_or_create_memory_conversation, reset_if_stale
from ...schemas import ConversationSchema, ConversationUpdate, MessageBase
from ..chat import build_messages
from ..config import AUDIO_SYSTEM_PROMPT
from . import log as voicelog


def get_history() -> tuple[list[dict], int]:
    """Load the wake conversation history as OpenAI messages, plus its ID.

    Backed by the singleton memory conversation (logic/memory.py). The replay
    reuses chat.build_messages, so prompt/agent/tool rows are rebuilt exactly
    like the chat UI does — one format, one source of truth. If the
    conversation has been idle for over an hour it is reset first (the hourly
    renewal), so a session that slept starts fresh. Best-effort: a DB failure
    degrades to a stateless turn with no session id, never an error.
    """
    try:
        with SessionLocal() as db:
            conversation = get_or_create_memory_conversation(db)
            reset_if_stale(conversation, db)
            schema = ConversationSchema.model_validate(conversation)
            return build_messages(schema, AUDIO_SYSTEM_PROMPT), conversation.id
    except Exception as exc:
        voicelog.log(f"history ! load failed: {exc}")
        return [], -1


def save_voice_turn(new_rows: list[MessageBase]) -> None:
    """Persist one voice turn's rows (prompt first) into the wake conversation.

    ``new_rows`` is composed at the call site: the transcript as the first
    'prompt' row, then the agent's actions in DB format (agent text and
    tool call/result records). Best-effort: a DB failure must never break the
    audio flow. The append via edit_conversation_logic refreshes last_used,
    which is exactly the idle clock reset_if_stale reads, so usage keeps the
    session rolling.
    """
    if not new_rows or not new_rows[0].text.strip():
        return
    try:
        with SessionLocal() as db:
            conversation = get_or_create_memory_conversation(db)
            edit_conversation_logic(conversation.id, ConversationUpdate(messages=new_rows), db=db)
    except Exception as exc:
        voicelog.log(f"history ! save failed: {exc}")
