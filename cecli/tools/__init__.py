# flake8: noqa: F401
# Import tool modules into the cecli.tools namespace

from . import (
    _yield,
    broadcast,
    delegate,
    explore_code,
    grep,
    inject_memory,
    manage_extensions,
    manage_resources,
    read_file,
    replace_facts,
    sample_facts,
    script,
    search_docs,
    search_facts,
    shell,
    undo_change,
    update_todo_list,
    write_file,
)
from .computer import computer

# List of all available tool modules for dynamic discovery
TOOL_MODULES = [
    shell,
    delegate,
    write_file,
    explore_code,
    _yield,
    broadcast,
    grep,
    inject_memory,
    manage_extensions,
    manage_resources,
    script,
    read_file,
    replace_facts,
    sample_facts,
    search_docs,
    search_facts,
    undo_change,
    update_todo_list,
    computer,
]
