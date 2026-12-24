"""
Optional access for AI agents (Claude or any other MCP client), off by default.

An agent can read the robot's state and file *proposals*. Only an operator, with the PIN, applies a proposal
from the Agent tab of the app. See store.py (files), safety.py (when a change may be applied), tools.py (what an agent
can ask for), proposals.py (approve / undo) and mcp.py (the protocol).
"""
