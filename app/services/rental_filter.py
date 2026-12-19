"""Local, deterministic screening. A match is not necessarily a strike."""
import re
import unicodedata

DIGITS = "zero one two three four five six seven eight nine".split()
WORDS = re.compile(r"\b(" + "|".join(DIGITS) + r"|oh)\b")
NUMBER = re.compile(r"(?<!\d)\+?\d(?:[\s.,()/_*–-]{0,6}\d){9,14}(?!\d)")
BANK = re.compile(r"\b(?:bank|account|acct|transfer|gtb|opay|palmpay|access bank|kuda|uba|zenith|moniepoint|pay into)\b")
SOCIAL = re.compile(r"\b(?:whats?\s*app|watsapp|telegram|instagram|snapchat|facebook|tiktok|twitter|ig|socials?)\b")
MOVE = re.compile(r"\b(?:dm|chat|reach|text|message|contact|call|add|follow|ping|find|move|send|share|give|drop|continue|take|your|my)\b")
LINK = re.compile(r"(?:https?://|www\.|\b(?:wa\.me|t\.me|x\.com|[a-z0-9-]+\.(?:com|net|ng|io|org|co|me|ly|app|link))\b|@[\w.]{2,})")


def detect(raw):
    text = "".join(c for c in unicodedata.normalize("NFKC", raw).casefold()
                   if unicodedata.category(c) != "Cf")
    text = re.sub(r"\s+dot\s+|\s*\.\s*", ".", text)
    text = re.sub(r"\b(?:double|triple)\s+(" + "|".join(DIGITS) + r"|\d)\b",
                  lambda m: " ".join([m[1]] * (2 if m[0].startswith("double") else 3)), text)
    text = WORDS.sub(lambda m: str(DIGITS.index(m[0])) if m[0] != "oh" else "0", text)
    text = re.sub(r"(?<=\d)o|o(?=\d)", "0", text)
    uncertain = None
    for m in NUMBER.finditer(text):
        digits = re.sub(r"\D", "", m[0])
        before = text[max(0, m.start()-40):m.start()]
        nearby = before + " " + text[m.end():m.end()+35]
        if re.search(r"(?:reference|ref|receipt|transaction id)[: #.-]*$", before) and not BANK.search(nearby) and not MOVE.search(text) and not SOCIAL.search(text):
            continue
        if re.fullmatch(r"(?:0|234)[789][01]\d{8}", digits) or m[0].startswith("+"):
            return "Phone number", not bool(re.search(r"\b(?:scam|fraud|report|do not|don.t|avoid)\b", text)), text, m.start()
        if len(digits) == 10 and BANK.search(nearby):
            return "Bank account details", True, text, m.start()
        if not re.search(r"(?:₦|ngn|rent|naira)[: ]*$", before):
            uncertain = ("Possible contact or account number", False, text, m.start())
    match = LINK.search(text)
    if match:
        return "External link or handle", False, text, match.start()
    social = SOCIAL.search(text)
    if social and (MOVE.search(text) or ":" in text or len(text.split()) <= 3):
        return "Off-platform contact", False, text, social.start()
    payment = re.search(r"\b(?:pay (?:me )?(?:directly|outside|offline|in cash)|send (?:me )?your (?:phone )?number|(?:pay|chat) (?:off|outside) fanecto|transfer (?:to|into) my|what(?:'s| is) your number)\b", text)
    if payment:
        return "Off-platform request", False, text, payment.start()
    return uncertain


def excerpt(text, pos):
    sample = text[max(0, pos-45):pos+90]
    sample = re.sub(r"[\d@]", "•", LINK.sub("[link or handle]", sample))
    return " ".join(sample.split())
