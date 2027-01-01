import pytest

from app.services.chatbot_language import reply_language


@pytest.mark.parametrize(
    "messages, expected",
    [
        (["Hi, I want to book an appointment"], "English"),
        (["I want an appointment", "knee pain", "10:20", "yes", "Ramesh Patel"], "English"),
        (["mare appointment levi che"], "Gujarati, typed in English letters"),
        (["mujhe appointment chahiye"], "Hindi, typed in English letters"),
        (["મારે appointment લેવી છે", "yes"], "Gujarati, in Gujarati script"),
        (["डॉक्टर की फीस बताइए"], "Hindi, in Devanagari script"),
        (["ok"], None),
    ],
)
def test_reply_language(messages, expected):
    assert reply_language(messages) == expected
