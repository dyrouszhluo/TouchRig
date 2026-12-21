"""Shared contract for the optional device, test and delivery providers."""


class Fault(Exception):
    """Expected failure. Only use public, bounded diagnostics here."""

    def __init__(self, code, message, exit_code=3):
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code


def tool(name, description, properties=None, required=()):
    """Define an extension with one schema for the CLI, MCP and Studio."""
    return {
        "name": "apploop_" + name,
        "description": description,
        "inputSchema": {
            "type": "object", "properties": properties or {},
            "required": list(required), "additionalProperties": False,
        },
    }
