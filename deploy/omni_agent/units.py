"""Names shared by deb service activation and status reporting."""

TARGET = "omni-agent.target"


def unit_name(proc: str) -> str:
    return f"omni-agent-{proc}.service"
