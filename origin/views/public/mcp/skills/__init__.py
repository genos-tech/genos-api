"""Genos Skills on MCP (MIP-2046): published to a connected client, never shown to the in-app agent.

Three tools, all reads, all MCP-only (see `secretary/__init__.py` for why those live outside
`origin/search_engine/`: this tree is not on the path of the billed `agent-evals` run, and the tools
are filed in `MCP_ONLY_REGISTRY`, which the in-app agent cannot read):

  * `list_my_skills`: what the member may run in this team, in the order `/name` resolves a name;
  * `get_skill`: one skill with its text, fenced as untrusted;
  * `run_skill`: the skill's steps as instructions for the CLIENT'S model. Genos runs no model and
    spends no Genos AI credits.

They exist only while `GENOS_SKILLS` is on (`McpTool.setting`): off, they are neither listed nor
callable. The rules live in `origin/services/skills/mcp.py`; one tool per module, as in
`search_engine/agent/tools/`.
"""

from django.conf import settings

from origin.search_engine.agent.tools import register_tool
from origin.views.public.mcp.skills.get_skill import GET_SKILL
from origin.views.public.mcp.skills.list_my_skills import LIST_MY_SKILLS
from origin.views.public.mcp.skills.run_skill import RUN_SKILL

SKILL_TOOLS = (LIST_MY_SKILLS, GET_SKILL, RUN_SKILL)

#: MIP-2789: appended to the handshake `instructions`. Server-specific, so not in `WORKING_RULES`
#: (which is a copy of the docs repo's block). Last, so the first 512 characters do not move.
INSTRUCTION = (
    "Skills. When the user types /name or asks for a Genos skill or routine, find it with "
    "`list_my_skills` and follow what `run_skill` returns."
)


def with_instruction(instructions: str) -> str:
    """The handshake text with the sentence about skills at the end. `GENOS_SKILLS` off: unchanged,
    because the tools it names are not published then."""
    if not getattr(settings, "GENOS_SKILLS", False):
        return instructions
    return f"{instructions}\n\n{INSTRUCTION}"


for _tool in SKILL_TOOLS:
    register_tool(_tool)
