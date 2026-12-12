"""Skill «Имаджинариум»: the board game for a phrase its own rules did not take (core/imaginarium.py does the whole
game, mostly without this). The history holds her moves as calls of this tool: while it was not a real one, she
called it all the same and got two errors (2026-12-12)."""
from core import imaginarium
from core.skills import Result, Skill, Tool


def move(args, person):
    r = {"intent": "imaginarium", "action": args["action"], "query": (args.get("riddle") or "").strip()}
    if r["action"] == "guess" and not r["query"]:
        r["query"] = imaginarium.known_riddle()
    say, call = imaginarium.run(r, person)
    return Result(f"{call[2]}\nSay exactly: {say}" if call else say, show=r.get("_show"))


SKILL = Skill(
    name="imaginarium",
    summary="настольная игра Имаджинариум: загадывает, подкладывает карту, угадывает по камерам",
    tools=[Tool(
        name="imaginarium",
        description=("Your move in the board game «Имаджинариум», by its cameras; the answer is on the TV, say it as "
                     "given. start - a new game; make - your riddle (riddle: the cell's condition, if any); put - "
                     "another's riddle is said: your card for it; guess - all cards are on the table: which is the "
                     "storyteller's; card - show and explain your own card after the vote; vote - why you guessed so; "
                     "ask - any question about the cards on the table in this round (riddle: the question): answered from "
                     "the shot made for the guess, never by looking with the eyes' tool - the camera may be put away; "
                     "result - the players tell how the round ended (riddle: their words); again - your last words of the game once more; stop - the game is over."),
        schema={"type": "object", "additionalProperties": False, "required": ["action"],
                "properties": {"action": {"type": "string", "enum": ["start", "make", "put", "guess", "card", "vote", "ask", "result", "again", "stop"]},
                               "riddle": {"type": "string", "description": "the storyteller's phrase"}}},
        handler=move,
    )],
)
