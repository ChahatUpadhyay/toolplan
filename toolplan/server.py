"""Run the shared demo tools as an MCP server over standard I/O."""

from .bridge import serve
from .demo import native, plan_tool
from .fixtures import FUNCTIONS


if __name__ == "__main__":
    serve([*FUNCTIONS, plan_tool(native())])
