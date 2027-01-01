"""Which language to tell the chat model to answer in. Left to the prompt alone, the model answers
English messages in Gujarati."""

import re

# Gujarati or Hindi typed in English letters.
_ROMAN_GUJARATI = {"che", "chhe", "mare", "maare", "tame", "tamaru", "kem", "nathi", "joie", "joiye", "karvi", "karvu", "su", "shu"}
_ROMAN_HINDI = {"hai", "hain", "mujhe", "mera", "meri", "kya", "nahi", "chahiye", "karna", "kab", "kaise"}
_ENGLISH = {
    "i", "my", "the", "is", "are", "am", "want", "need", "please", "what", "when", "where", "how", "can",
    "do", "have", "book", "cancel", "reschedule", "appointment", "hello", "hi", "pain", "fees",
}


def reply_language(patient_messages: list[str]) -> str | None:
    """patient_messages is oldest first. A message that shows no language, such as "yes", a time or
    a name, is skipped in favour of the one before it. None if nothing shows one."""
    for text in reversed(patient_messages):
        if re.search("[\u0a80-\u0aff]", text):
            return "Gujarati, in Gujarati script"
        if re.search("[\u0900-\u097f]", text):
            return "Hindi, in Devanagari script"
        words = set(re.findall("[a-z]+", text.lower()))
        if words & _ROMAN_GUJARATI:
            return "Gujarati, typed in English letters"
        if words & _ROMAN_HINDI:
            return "Hindi, typed in English letters"
        if words & _ENGLISH:
            return "English"
    return None
