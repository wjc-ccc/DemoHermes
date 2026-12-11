"""Offline models read the public text format; scoring data stays out of it."""
import json
import re


def memory_output(cards=(), *, skipped=(), **kwargs):
    return json.dumps({"cards": list(cards), "skipped": list(skipped)}, **kwargs)


def decode_memory_input(text):
    sources, cards = [], []
    turn = None
    block = None
    card = None
    for line in text.splitlines():
        match = re.fullmatch(r"## Turn (\S+) \| Session (\S+)", line)
        if match:
            turn = {"turn_id": match[1], "session_id": match[2], "user_message_id": "",
                    "user_text": "", "assistant": [], "tools": []}
            sources.append(turn)
        match = re.fullmatch(r"### Source (\S+) \| Role (\S+) \| Offset (\d+) \| Total (\d+)", line)
        if match:
            block = {"id": match[1], "role": match[2], "lines": []}
        elif line == "### End source":
            content = "\n".join(block["lines"])
            if block["role"] == "user":
                turn.update(user_message_id=block["id"], user_text=content)
            elif block["role"] == "tool":
                turn["tools"].append({"tool_call_id": block["id"], "result": content})
            else:
                turn["assistant"].append({"message_id": block["id"], "text": content})
            block = None
        elif line == "### Existing card":
            card = {}
        elif line == "### End card":
            cards.append(card)
            card = None
        elif card is not None:
            if line.startswith("Kind: "):
                card["kind"] = line[6:]
            elif line.startswith("Card ID: "):
                card["card_ref"] = line[9:]
            elif line.startswith("{"):
                card["payload"] = json.loads(line)
        elif block is not None and line.startswith("> "):
            block["lines"].append(line[2:])
    return {"sources": sources, "existing_cards": cards}
