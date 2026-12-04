import re

from nemoguardrails.actions import action

SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")


@action()
async def mask_ssn(context: dict = None):
    return SSN.sub("[SSN]", (context or {}).get("user_message", ""))


@action()
async def mask_ssn_output(context: dict = None):
    return SSN.sub("[SSN]", (context or {}).get("bot_message", ""))
