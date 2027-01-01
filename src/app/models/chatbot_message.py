from datetime import datetime

import pymongo
from beanie import Document
from pydantic import Field

from app.db.base import utcnow

CHATBOT_MESSAGE_TTL_SECONDS = 7 * 24 * 60 * 60


class ChatbotMessage(Document):
    """One line of a WhatsApp chatbot conversation, kept so follow-up questions make sense.
    These can contain health details, so MongoDB deletes them after 7 days.
    """

    phone_number: str  # E.164
    role: str  # "user" or "assistant"
    text: str
    # Interakt's id of the patient's message; unique, so a redelivered webhook is answered once.
    provider_message_id: str | None = None
    created_at: datetime = Field(default_factory=utcnow)

    class Settings:
        name = "chatbot_messages"
        indexes = [
            pymongo.IndexModel([("phone_number", pymongo.ASCENDING), ("created_at", pymongo.DESCENDING)]),
            pymongo.IndexModel(
                [("provider_message_id", pymongo.ASCENDING)],
                unique=True,
                partialFilterExpression={"provider_message_id": {"$type": "string"}},
            ),
            pymongo.IndexModel([("created_at", pymongo.ASCENDING)], expireAfterSeconds=CHATBOT_MESSAGE_TTL_SECONDS),
        ]
