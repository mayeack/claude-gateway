"""Claude as the Client Value Assistant.

The PseudoCo Assistant answers consultants about their clients: Cisco Duo says
who is asking and which clients they are assigned to, Splunk Agent
Observability's Controls check the question and the answer, and every turn is
recorded in Splunk and in the Agent stream. This package does the same around
Claude Code, in one folder (the "Client Value Assistant" folder) whose hooks
call ``/cv/hook/<event>`` on the gateway and whose only tools are the five
client-file tools served by ``claude-gateway client-value mcp``.

What comes from the assistant's own code, unchanged (``assistant.py`` loads it
from the assistant's checkout): which client a question names and whether the
consultant is assigned to it, whether it is off topic, the kind of question,
the five SharePoint-shaped file tools and their scoping, and how a steered
answer's figures are withheld.

What is here: the Duo sign-in and group lookup (``duo.py``), the per-turn file
budget around the tools (``tools.py``), the Controls calls (``controls.py``),
the turn's Splunk events (``events.py``), its Agent Observability trace
(``trace.py``), and the hook handling that ties them together
(``surface.py``).
"""
