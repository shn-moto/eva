"""Skill "где кто": where a family member is by their Meshtastic board, for a phrase the local router did not take
(«папа уже далеко уехал?»). The usual «где папа» goes by rules, without Claude (core/simple.py)."""
from core import mesh
from core.skills import Result, Skill, Tool


def family_position(args, person):
    args = dict(args, name=mesh.meant(args["name"], person))
    hit = mesh.node_of(args["name"])
    label = None if hit else mesh.relative(args["name"])
    out = label and not person.guessed and mesh.tell_home(label, person)
    if out:
        return f"{out} Своей платы в мештастике нет: где человек вне дома, не видно."
    if not hit:
        return (f"У «{args['name']}» нет своей платы в мештастике. Есть у: {', '.join(mesh.nodes().values()) or 'никого'}. "
                f"Дома ли человек - who_heard.")
    if person.guessed:
        return "Голос узнан неуверенно: где человек, не говори, попроси повторить чуть дольше."
    text, show = mesh.tell(*hit, person)
    if show and person.channel == "voice":
        from core import meshmap
        meshmap.show(*hit)
        show = None
    return Result(text, show=show)


SKILL = Skill(
    name="mesh",
    summary="где сейчас человек из семьи: точка его платы Meshtastic",
    tools=[Tool(
        name="family_position",
        description=("Where a family member is outdoors: the last position of their Meshtastic radio board, in words (landmarks, "
                     "distance from home) and how old it is; when it is old, whether their phone or voice is at home; a map is shown by itself (on the TV; live in Telegram). Never say coordinates. "
                     "An old point is not «now»: say its age."),
        schema={"type": "object", "additionalProperties": False, "required": ["name"],
                "properties": {"name": {"type": "string", "description": "who, as the family calls them"}}},
        handler=family_position,
    )],
)
