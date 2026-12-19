import asyncio
import base64
import json
import logging
import os
import platform
import random
import time
import traceback
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import xxhash

from cecli.args import AGENT_CONFIG_LIST_FIELDS
from cecli.change_tracker import ChangeTracker
from cecli.helpers import nested, responses
from cecli.helpers.agents.service import AgentService
from cecli.helpers.agents.tree import AgentTree
from cecli.helpers.background_commands import BackgroundCommandManager
from cecli.helpers.browser import export_active_cdp_url
from cecli.helpers.conversation import (
    ConversationService,
    MessageTag,
    is_harness_message,
    wrap_context,
)
from cecli.helpers.similarity import (
    cosine_similarity,
    create_bigram_vector,
    normalize_vector,
)
from cecli.helpers.skills import SkillsManager
from cecli.hooks import HookIntegration
from cecli.mcp import LocalServer, McpServerManager
from cecli.run_cmd import get_shell_info, get_windows_parent_process_name
from cecli.tools.utils.base_tool import BaseTool
from cecli.tools.utils.registry import ToolRegistry
from cecli.utils import copy_tool_call, tool_call_to_dict

from .base_coder import Coder

from cecli.helpers.coroutines import interruptible  # isort:skip

logger = logging.getLogger(__name__)


class AgentCoder(Coder):
    """Mode where the LLM autonomously manages which files are in context."""

    edit_format = "agent"
    prompt_format = "agent"
    context_management_enabled = True

    hashlines = True
    stop_on_empty = False

    def __init__(self, *args, **kwargs):
        if kwargs.get("uuid", None):
            self.uuid = kwargs.get("uuid")

        self.start_up_errors = []
        self.recently_removed = {}
        self.tool_usage_history = []
        self.loaded_custom_tools = []
        self.tool_usage_retries = 20
        self.last_round_tools = []
        self.tool_call_vectors = []
        self.tool_similarity_threshold = 0.95
        self.max_tool_vector_history = 20
        self.read_tools = {
            "shell",
            "explorecode",
            "readfile",
            "grep",
            "updatetodolist",
            "searchfacts",
            "samplefacts",
        }
        self.write_tools = {
            "shell",
            "writefile",
            "undochange",
            "replacefacts",
            "injectmemory",
        }
        self.edit_allowed = True
        self.max_tool_calls = 10000
        self.large_file_token_threshold = 8192
        self.skills_manager = None
        self.change_tracker = ChangeTracker()
        self.args = kwargs.get("args")
        self.files_added_in_exploration = set()
        self.file_read_cache = set()
        self.tool_call_count = 0
        self.turn_count = 0
        self._last_edited_file = None
        self._cur_message_divider = None
        self.allowed_context_blocks = set()
        self.context_block_tokens = {}
        self.context_blocks_cache = {}
        self.current_tasks = []
        self.hot_reload_enabled = False
        self.tokens_calculated = False
        self.approvals_policy = None
        self.agent_finished = False
        init_metadata = kwargs.pop("init_metadata", {})
        self.agent_config = self._get_agent_config(config=init_metadata)
        self.max_sub_agents = self.agent_config.get("max_sub_agents", 30)
        self.sub_agent_paths = self.agent_config.get("subagent_paths", [])
        self._setup_agent()

        # primary_root is needed early so the skills and tool registries can
        # resolve relative paths against the primary workspace root rather than
        # this coder's (possibly overridden) local root. base_coder re-affirms
        # and keeps this value in super().__init__().
        self.primary_root = kwargs.get("primary_root") or getattr(self, "primary_root", None)

        # Allow a sub-agent to target a different working root (multi-project workspace).
        if not kwargs.get("root"):
            configured_root = self.agent_config.get("root")
            if configured_root:
                kwargs["root"] = configured_root

        self._initialize_skills_manager(
            self.agent_config, root=kwargs.get("root", self.primary_root)
        )
        AgentService.build_registry(
            self.sub_agent_paths, root=kwargs.get("root", self.primary_root)
        )
        ToolRegistry.build_registry(
            agent_config=self.agent_config, root=kwargs.get("root", self.primary_root)
        )

        self.loaded_custom_tools = ToolRegistry.loaded_custom_tools
        super().__init__(*args, **kwargs)

    def post_init(self):
        super().post_init()

        export_active_cdp_url(getattr(self.args, "browser", None), include_default_ports=True)

        if not self._inherited_tools:
            # Populate per-instance tool and server filters from config
            included, excluded = ToolRegistry.resolve_tool_filters(
                self.agent_config.get("tools_includelist", []),
                self.agent_config.get("tools_excludelist", []),
            )
            self.registered_tools["included"] = included
            self.registered_tools["excluded"] = excluded
            self.registered_servers["included"] = set(
                map(str.lower, self.agent_config.get("servers_includelist", []))
            )
            self.registered_servers["excluded"] = set(
                map(str.lower, self.agent_config.get("servers_excludelist", []))
            )

        for err in self.start_up_errors:
            self.io.tool_warning(err)

        self.start_up_errors = []
        # Preserve the original 10000 setting now that max tool calls is configurable
        self.max_tool_calls = self.max_tool_calls * 400

    def _setup_agent(self):
        os.makedirs(".cecli/temp", exist_ok=True)

    def _get_agent_config(self, config=None):
        """
        Parse and return agent configuration from args.agent_config.

        Args:
            config: Optional dict of metadata (e.g. sub-agent front matter)
                    that is merged on top of args.agent_config. Parameter
                    takes priority over args.agent_config values.

        Returns:
            dict: Agent configuration with defaults for missing values
        """
        from cecli.helpers.approvals.agents import extract_agent_approval_policy
        from cecli.helpers.approvals.config import ApprovalsPolicy

        config = config or {}

        # init_metadata provides agent-config directly, replacing args
        if "agent_config" in config and config["agent_config"]:
            config = config["agent_config"]
        # Primary agent: load from args.agent_config
        elif (
            hasattr(self, "args")
            and self.args
            and hasattr(self.args, "agent_config")
            and self.args.agent_config
        ):
            try:
                args_config = json.loads(self.args.agent_config)

                # Validate that array fields are lists, wrap scalars in lists
                list_fields = AGENT_CONFIG_LIST_FIELDS

                for field in list_fields:
                    if field in args_config:
                        if args_config[field] is None:
                            # YAML null / JSON null -> treat as empty list
                            args_config[field] = []
                        elif not isinstance(args_config[field], list):
                            self.start_up_errors.append(
                                f"agent-config field '{field}' should be a list but got "
                                f"{type(args_config[field]).__name__}, wrapping in list"
                            )
                            args_config[field] = [args_config[field]]

                # Merge metadata (caller-provided config) on top of
                # args.agent_config so sub-agent front matter takes priority.
                args_config.update(config)
                config = args_config

            except (json.JSONDecodeError, TypeError) as e:
                self.start_up_errors.append(f"Failed to parse agent-config JSON: {e}")
                return {}

        config["large_file_token_threshold"] = nested.getter(
            config, "large_file_token_threshold", 8192
        )
        config["show_lint_errors"] = nested.getter(config, "show_lint_errors", False)

        config["command_timeout"] = nested.getter(config, "command_timeout", 30)
        config["allowed_commands"] = nested.getter(config, "allowed_commands", [])
        config["hot_reload"] = nested.getter(config, "hot_reload", False)
        config["diff_colors"] = nested.getter(config, "diff_colors", True)
        config["allow_nested_delegation"] = nested.getter(config, "allow_nested_delegation", False)
        config["allow_scripting"] = bool(
            nested.first_present(config, ["allow_scripting", "allow_orchestration"], True)
        )
        config["max_sub_agents"] = nested.getter(config, "max_sub_agents", 30)

        if config["max_sub_agents"] == -1:
            config["max_sub_agents"] = 2 ^ 31 - 1

        config["tools_paths"] = nested.getter(config, ["tools_paths", "tool_paths"], [])
        config["tools_includelist"] = nested.getter(
            config, ["tools_includelist", "tools_whitelist"], []
        )
        config["tools_excludelist"] = nested.getter(
            config,
            ["tools_excludelist", "tools_blacklist"],
            [
                "manageextensions",
                "searchfacts",
                "searchdocs",
                "replacefacts",
                "samplefacts",
                "injectmemory",
            ],
        )

        if config["tools_includelist"]:
            config["tools_includelist"].append("yield")

        config["servers_includelist"] = nested.getter(
            config, ["servers_includelist", "servers_whitelist"], []
        )
        config["servers_excludelist"] = nested.getter(
            config, ["servers_excludelist", "servers_blacklist"], []
        )

        config["include_context_blocks"] = set(
            nested.getter(
                config,
                "include_context_blocks",
                {
                    # "context_summary",
                    # "directory_structure",
                    "environment_info",
                    "browser_automation",
                    "app_automation",
                    # "git_status",
                    # "symbol_outline",
                    "todo_list",
                    "sub_agents",
                    "skills",
                    "servers",
                    "memory_facts",
                },
            )
        )
        config["exclude_context_blocks"] = set(nested.getter(config, "exclude_context_blocks", []))

        if config["allow_scripting"]:
            config["include_context_blocks"].add("orchestration")
            config["exclude_context_blocks"].discard("orchestration")
        else:
            config["include_context_blocks"].discard("orchestration")
            config["exclude_context_blocks"].add("orchestration")
            if "script" not in config["tools_excludelist"]:
                config["tools_excludelist"].append("script")

        base_policy = nested.getter(self, "args.approvals_policy")

        if not isinstance(base_policy, ApprovalsPolicy):
            io_policy = nested.getter(self, "io.approvals")
            base_policy = io_policy if isinstance(io_policy, ApprovalsPolicy) else None

        try:
            self.approvals_policy = extract_agent_approval_policy(config, base_policy=base_policy)
        except ValueError as exc:
            self.start_up_errors.append(f"Invalid agent-config approvals: {exc}")
            self.approvals_policy = base_policy

        self.large_file_token_threshold = config["large_file_token_threshold"]
        self.hot_reload_enabled = config["hot_reload"]
        self.allowed_context_blocks = config["include_context_blocks"]

        for context_block in config["exclude_context_blocks"]:
            try:
                self.allowed_context_blocks.remove(context_block)
            except KeyError:
                pass

        if config.get("creator_mode") or config.get("allow_external_paths"):
            if "searchdocs" in config["tools_excludelist"]:
                config["tools_excludelist"].remove("searchdocs")
            if "creator_requirements" not in config["exclude_context_blocks"]:
                config["include_context_blocks"].add("creator_requirements")

        if "skills" in self.allowed_context_blocks:
            config["skills_paths"] = nested.getter(config, "skills_paths", [])
            config["skills_includelist"] = nested.getter(
                config, ["skills_includelist", "skills_whitelist"], []
            )
            config["skills_excludelist"] = nested.getter(
                config, ["skills_excludelist", "skills_blacklist"], []
            )
            config["skills_init"] = nested.getter(config, ["skills_init", "skills_startup"], [])

        if "skills" not in self.allowed_context_blocks or not nested.getter(
            config, "skills_paths", []
        ):
            config["tools_excludelist"].append("loadskill")
            config["tools_excludelist"].append("removeskill")

        return config

    def _initialize_skills_manager(self, config, root=None):
        """
        Initialize the skills manager with the configured directory paths and filters.
        """
        try:
            self.skills_manager = SkillsManager(
                directory_paths=config.get("skills_paths", []),
                include_list=config.get("skills_includelist", []),
                exclude_list=config.get("skills_excludelist", []),
                initialize_list=config.get("skills_init", []),
                root=root or self.root or self.primary_root,
                coder=self,
            )
        except Exception as e:
            self.io.tool_warning(f"Failed to initialize skills manager: {str(e)}")

    def show_announcements(self):
        super().show_announcements()
        if self.loaded_custom_tools:
            self.io.tool_output(f"Loaded custom tools: {', '.join(self.loaded_custom_tools)}")

    def get_local_tool_schemas(self):
        """Returns the JSON schemas for all local tools using the tool registry."""
        schemas = []
        for tool_name in ToolRegistry.get_registered_tools():
            tool_module = ToolRegistry.get_tool(tool_name)
            if hasattr(tool_module, "SCHEMA"):
                schemas.append(tool_module.SCHEMA)
        return schemas

    async def initialize_mcp_tools(self):
        if not self.mcp_manager:
            verbose = getattr(self.args, "verbose", False) if self.args else False
            self.mcp_manager = McpServerManager([], self.io, verbose)

        await self._initialize_local_server()
        await self._connect_configured_servers()

    async def _initialize_local_server(self):
        server_name = "Local"
        server = self.mcp_manager.get_server(server_name)

        # We have already initialized local server and its connected
        # then no need to duplicate work
        if server is not None and server.is_connected:
            return

        # If we dont have any tools for local server to use, no point in creating it then
        local_tools = self.get_local_tool_schemas()
        if not local_tools:
            return

        if server is None:
            local_server_config = {"name": server_name}
            local_server = LocalServer(local_server_config)

            await self.mcp_manager.add_server(local_server, connect=True)
        else:
            await self.mcp_manager.connect_server(server_name)

    async def _connect_configured_servers(self):
        """Open connections for servers named in this agent's ``servers`` allowlist.

        ``McpServerManager.spawn_child`` only mirrors servers the parent already
        had connected, so a workflow's declarative ``servers:`` list would never
        open a connection for servers that are disabled by default (or whose
        parent connection failed).
        """
        included = getattr(self, "registered_servers", {}).get("included") or set()

        for name in sorted(included):
            if name == "local":
                continue

            server = self.mcp_manager.get_server(name)
            if server is None:
                self.io.tool_warning(
                    f"MCP server '{name}' is required by this agent but is not configured"
                )
                continue

            if server.is_connected:
                continue

            if not await self.mcp_manager.connect_server(server.name):
                self.io.tool_warning(
                    f"Failed to connect MCP server '{server.name}' required by this agent"
                )

    async def _execute_mcp_tool(self, server, tool_name, params):
        """Helper to execute a single MCP tool call, created from legacy format."""
        from cecli.tools.utils.responses import ToolResponse

        async def _exec_async():
            function_dict = {"name": tool_name, "arguments": json.dumps(params)}
            tool_call_dict = {
                "id": f"mcp-tool-call-{time.time()}",
                "function": function_dict,
                "type": "function",
            }
            try:
                session = await server.connect()
                call_result = await self.call_mcp_tool_from_session(session, tool_call_dict)
            except Exception as e:
                if server.is_session_expired_error(e):
                    try:
                        session = await server.reconnect()
                        call_result = await self.call_mcp_tool_from_session(session, tool_call_dict)
                    except Exception as retry_exc:
                        self.io.tool_warning(
                            f"Executing {tool_name} on {server.name} failed after reconnect:\n"
                            f"Error: {retry_exc}"
                        )
                        return f"Error executing tool call {tool_name}: {retry_exc}"
                else:
                    self.io.tool_warning(
                        f"Executing {tool_name} on {server.name} failed:\nError: {e}"
                    )
                    return f"Error executing tool call {tool_name}: {e}"
            try:
                content_parts = []
                if call_result.content:
                    for item in call_result.content:
                        if hasattr(item, "resource"):
                            resource = item.resource
                            if hasattr(resource, "text"):
                                content_parts.append(resource.text)
                            elif hasattr(resource, "blob"):
                                try:
                                    decoded_blob = base64.b64decode(resource.blob).decode("utf-8")
                                    content_parts.append(decoded_blob)
                                except (UnicodeDecodeError, TypeError):
                                    name = getattr(resource, "name", "unnamed")
                                    mime_type = getattr(resource, "mimeType", "unknown mime type")
                                    content_parts.append(
                                        f"[embedded binary resource: {name} ({mime_type})]"
                                    )
                        elif hasattr(item, "text"):
                            content_parts.append(item.text)
                return "".join(content_parts)
            except Exception as e:
                self.io.tool_warning(f"Executing {tool_name} on {server.name} failed:\nError: {e}")
                return f"Error executing tool call {tool_name}: {e}"

        result, interrupted = await interruptible(_exec_async(), self.interrupt_event)

        response = ToolResponse(tool_name)
        if interrupted:
            response.append_error("Tool execution interrupted by user.")
        elif isinstance(result, str) and result.startswith("Error executing tool call"):
            response.append_error(result)
        else:
            response.append_result(result)
        return response

    def _calculate_context_block_tokens(self, force=False):
        """
        Calculate token counts for all enhanced context blocks.
        This is the central method for calculating token counts,
        ensuring they're consistent across all parts of the code.

        This method populates the cache for context blocks and calculates tokens.

        Args:
            force: If True, recalculate tokens even if already calculated
        """
        if hasattr(self, "tokens_calculated") and self.tokens_calculated and not force:
            return
        self.context_block_tokens = {}
        if not hasattr(self, "context_blocks_cache"):
            self.context_blocks_cache = {}
        try:
            self.context_blocks_cache = {}
            block_types = [
                "environment_info",
                "browser_automation",
                "app_automation",
                "directory_structure",
                "git_status",
                "symbol_outline",
                "skills",
                "servers",
                "sub_agents",
                "orchestration",
                "creator_requirements",
            ]
            for block_type in block_types:
                if block_type in self.allowed_context_blocks:
                    block_content = self._generate_context_block(block_type)
                    if block_content:
                        self.context_block_tokens[block_type] = self.get_active_model().token_count(
                            block_content
                        )
            self.tokens_calculated = True
        except Exception:
            pass

    def _generate_context_block(self, block_name):
        """
        Generate a specific context block and cache it.
        This is a helper method for get_cached_context_block.
        """
        content = None
        if block_name == "environment_info":
            content = self.get_environment_info()
        elif block_name == "directory_structure":
            content = self.get_directory_structure()
        elif block_name == "git_status":
            content = self.get_git_status()
        elif block_name == "symbol_outline":
            content = self.get_context_symbol_outline()
        elif block_name == "context_summary":
            content = self.get_context_summary()
        elif block_name == "creator_requirements":
            content = self.get_creator_requirements_context()
        elif block_name == "todo_list":
            content = self.get_todo_list()
        elif block_name == "skills":
            content = self.get_skills_context()
        elif block_name == "browser_automation":
            content = self.get_browser_automation_context()
        elif block_name == "app_automation":
            content = self.get_app_automation_context()
        elif block_name == "servers":
            content = self.get_servers_context()
        elif block_name == "orchestration":
            content = self.get_orchestration_context()
        elif block_name == "sub_agents" and (
            not self.parent_uuid or self.agent_config.get("allow_nested_delegation", False)
        ):
            content = self.get_sub_agents_context()
        if content is not None:
            self.context_blocks_cache[block_name] = content
        return content

    def get_cached_context_block(self, block_name):
        """
        Get a context block from the cache, or generate it if not available.
        This should be used by format_chat_chunks to avoid regenerating blocks.

        This will ensure tokens are calculated if they haven't been yet.
        """
        if not hasattr(self, "tokens_calculated") or not self.tokens_calculated:
            self._calculate_context_block_tokens()
        if hasattr(self, "context_blocks_cache") and block_name in self.context_blocks_cache:
            return self.context_blocks_cache[block_name]
        return self._generate_context_block(block_name)

    def get_context_symbol_outline(self):
        """
        Generate a symbol outline for files currently in context using Tree-sitter,
        bypassing the cache for freshness.
        """
        if not self.repo_map:
            return None
        try:
            result = ""
            result += "## Symbol Outline (Current Context)\n\n"
            result += (
                "Code definitions (classes, functions, methods, etc.) found in files currently in"
                " chat context."
            )
            result += "\n\n"
            files_to_outline = (
                list(self.abs_fnames)
                + list(self.abs_read_only_fnames)
                + list(getattr(self, "abs_read_only_stubs_fnames", set()))
            )
            if not files_to_outline:
                result += "No files currently in context.\n"
                return wrap_context("symbol_outline", result)
            all_tags_by_file = defaultdict(list)
            has_symbols = False
            if not self.repo_map:
                self.io.tool_warning("RepoMap not initialized, cannot generate symbol outline.")
                return None
            for abs_fname in sorted(files_to_outline):
                rel_fname = self.get_rel_fname(abs_fname)
                try:
                    tags = list(self.repo_map.get_tags_raw(abs_fname, rel_fname))
                    if tags:
                        all_tags_by_file[rel_fname].extend(tags)
                        has_symbols = True
                except Exception as e:
                    self.io.tool_warning(f"Could not get symbols for {rel_fname}: {e}")
            if not has_symbols:
                result += "No symbols found in the current context files.\n"
            else:
                for rel_fname in sorted(all_tags_by_file.keys()):
                    tags = sorted(all_tags_by_file[rel_fname], key=lambda t: (t.line, t.name))
                    definition_tags = []
                    for tag in tags:
                        kind_to_check = tag.specific_kind or tag.kind
                        if (
                            kind_to_check
                            and kind_to_check.lower() in self.repo_map.definition_kinds
                        ):
                            definition_tags.append(tag)
                    if definition_tags:
                        result += f"### {rel_fname}\n"
                        for tag in definition_tags:
                            line_info = (
                                f", lines {tag.start_line + 1} - {tag.end_line + 1}"
                                if tag.line >= 0
                                else ""
                            )
                            kind_to_check = tag.specific_kind or tag.kind
                            result += f"- {tag.name} ({kind_to_check}{line_info})\n"
                        result += "\n"
            return wrap_context("symbol_outline", result.strip())
        except Exception as e:
            self.io.tool_error(f"Error generating symbol outline: {str(e)}")
            return None

    def format_chat_chunks(self):
        """
        Override parent's format_chat_chunks to include enhanced context blocks with a
        cleaner, more hierarchical structure for better organization.

        Optimized for prompt caching by placing context blocks strategically:
        1. Relatively static blocks (directory structure, environment info) before done_messages
        2. Dynamic blocks (context summary, symbol outline, git status) after chat_files

        This approach preserves prefix caching while providing fresh context information.
        """

        # Choose appropriate fence based on file content
        self.choose_fence()

        ConversationService.get_chunks(self).initialize_conversation_system()

        # Clean up ConversationFiles and remove corresponding messages
        ConversationService.get_chunks(self).cleanup_files()

        # Add reminder message with list of readonly and editable files
        ConversationService.get_chunks(self).add_file_list_reminder()

        # Add system messages (including examples and reminder)
        # For sub-agents, use their specific system prompt via AgentService lookup
        # For primary agents, use the default system messages flow
        needs_system_prompts = True
        if hasattr(self, "parent_uuid") and self.parent_uuid:
            service = AgentService.get_instance(self)
            info = service.sub_agents.get(self.uuid)
            if info:
                config = AgentService.get_registry().get(info.name)
                if config and config.prompt and config.prompt.strip():
                    prompt = config.prompt
                    if not is_harness_message(prompt):
                        prompt = wrap_context("role_and_directives", prompt)
                    ConversationService.get_chunks(self).add_system_message(prompt)
                    needs_system_prompts = False

        if needs_system_prompts:
            ConversationService.get_chunks(self).add_system_messages()

        # Add static context blocks (priority 50 - between SYSTEM and EXAMPLES)
        ConversationService.get_chunks(self).add_static_context_blocks()

        # Add rules messages
        ConversationService.get_chunks(self).add_rules_messages()

        # Handle file messages using conversation module helper methods
        # These methods will add messages to ConversationManager
        ConversationService.get_chunks(self).add_repo_map_messages()

        # Add pre-message context blocks (priority 125 - between REPO and READONLY_FILES)
        ConversationService.get_chunks(self).add_pre_message_context_blocks()

        ConversationService.get_chunks(self).add_active_skills_messages(
            getattr(self, "skills_manager", None)
        )

        ConversationService.get_chunks(self).add_readonly_files_messages()
        ConversationService.get_chunks(self).add_chat_files_messages()

        ConversationService.get_manager(self).flush_queue()

        # Add post-message context blocks (priority 250 - between CUR and REMINDER)
        ConversationService.get_chunks(self).add_post_message_context_blocks()

        # Background command output is debounced independently so it is not
        # re-dumped every turn as its contents mutate slightly
        ConversationService.get_chunks(self).add_background_command_output()

        # Add sub-agent states context block (same priority as post-message blocks)
        ConversationService.get_chunks(self).add_sub_agent_states()

        ConversationService.get_chunks(self).add_randomized_cta()

        return ConversationService.get_manager(self).get_messages_dict()

    def get_context_summary(self):
        """
        Generate a summary of the current context, including file content tokens and additional context blocks,
        with an accurate total token count.
        """
        if hasattr(self, "context_blocks_cache") and "context_summary" in self.context_blocks_cache:
            return self.context_blocks_cache["context_summary"]
        try:
            if not hasattr(self, "context_block_tokens") or not self.context_block_tokens:
                self._calculate_context_block_tokens()
            result = ""
            result += "## Current Context Overview\n\n"
            max_input_tokens = self.get_active_model().info.get("max_input_tokens") or 0
            if max_input_tokens:
                result += f"Model context limit: {max_input_tokens:,} tokens\n\n"
            total_file_tokens = 0
            editable_tokens = 0
            readonly_tokens = 0
            editable_files = []
            readonly_files = []
            if self.abs_fnames:
                result += "### Editable Files\n\n"
                for fname in sorted(self.abs_fnames):
                    rel_fname = self.get_rel_fname(fname)
                    content = self.io.read_text(fname)
                    if content is not None:
                        tokens = self.get_active_model().token_count(content)
                        total_file_tokens += tokens
                        editable_tokens += tokens
                        size_indicator = (
                            "Large" if tokens > 5000 else "Medium" if tokens > 1000 else "Small"
                        )
                        editable_files.append(
                            f"- {rel_fname}: {tokens:,} tokens ({size_indicator})"
                        )
                if editable_files:
                    result += "\n".join(editable_files) + "\n\n"
                    result += (
                        f"**Total editable: {len(editable_files)} files,"
                        f" {editable_tokens:,} tokens**\n\n"
                    )
                else:
                    result += "No editable files in context\n\n"
            if self.abs_read_only_fnames:
                result += "### Read-Only Files\n\n"
                for fname in sorted(self.abs_read_only_fnames):
                    rel_fname = self.get_rel_fname(fname)
                    content = self.io.read_text(fname)
                    if content is not None:
                        tokens = self.get_active_model().token_count(content)
                        total_file_tokens += tokens
                        readonly_tokens += tokens
                        size_indicator = (
                            "Large" if tokens > 5000 else "Medium" if tokens > 1000 else "Small"
                        )
                        readonly_files.append(
                            f"- {rel_fname}: {tokens:,} tokens ({size_indicator})"
                        )
                if readonly_files:
                    result += "\n".join(readonly_files) + "\n\n"
                    result += (
                        f"**Total read-only: {len(readonly_files)} files,"
                        f" {readonly_tokens:,} tokens**\n\n"
                    )
                else:
                    result += "No read-only files in context\n\n"
            if getattr(self, "abs_read_only_stubs_fnames", None):
                result += "### Read-Only Stub Files\n\n"
                stub_files = []
                stub_tokens = 0
                for fname in sorted(self.abs_read_only_stubs_fnames):
                    rel_fname = self.get_rel_fname(fname)
                    stub_content = self.get_file_stub(fname)
                    if stub_content:
                        tokens = self.get_active_model().token_count(stub_content)
                        total_file_tokens += tokens
                        stub_tokens += tokens
                        size_indicator = (
                            "Large" if tokens > 5000 else "Medium" if tokens > 1000 else "Small"
                        )
                        stub_files.append(
                            f"- {rel_fname} (stub): {tokens:,} tokens ({size_indicator})"
                        )
                if stub_files:
                    result += "\n".join(stub_files) + "\n\n"
                    result += (
                        f"**Total read-only stubs: {len(stub_files)} files,"
                        f" {stub_tokens:,} tokens**\n\n"
                    )
                else:
                    result += "No read-only stub files in context\n\n"
            extra_tokens = sum(self.context_block_tokens.values())
            total_tokens = total_file_tokens + extra_tokens
            result += f"**Total files usage: {total_file_tokens:,} tokens**\n\n"
            result += f"**Additional context usage: {extra_tokens:,} tokens**\n\n"
            result += f"**Total context usage: {total_tokens:,} tokens**"
            if max_input_tokens:
                percentage = total_tokens / max_input_tokens * 100
                result += f" ({percentage:.1f}% of limit)"
                if percentage > 80:
                    result += "\n\n⚠ **Context is getting full!**\n"
                    result += "- Remove non-essential files, skills and tool servers via the `ManageResources` tool.\n"
                    result += "- Keep only essential files, skills, and MCP servers in context for best performance"
            result = wrap_context("context_summary", result)
            if not hasattr(self, "context_blocks_cache"):
                self.context_blocks_cache = {}
            self.context_blocks_cache["context_summary"] = result
            return result
        except Exception as e:
            self.io.tool_error(f"Error generating context summary: {str(e)}")
            return None

    def get_environment_info(self):
        """
        Generate an environment information context block with key system details.
        Returns formatted string with working directory, platform, date, and other relevant environment details,
        including the agent's own identity and the primary agent's UUID.
        """
        try:
            current_date = datetime.now().strftime("%Y-%m-%d")
            platform_info = platform.platform()
            language = self.get_user_language() or "English"
            result = ""
            result += "## Environment Information\n\n"
            result += f"- Working directory: {self.root}\n"
            result += f"- Current date: {current_date}\n"
            result += f"- Platform: {platform_info}\n"
            result += f"- Shell: {get_shell_info()}\n"
            result += f"- Language preference: {language}\n"

            # Agent identity so the model can recognise itself and the primary
            # agent. Kept here (a static context block) rather than in the
            # sub-agent states block to avoid re-injecting an agent's own
            # identity whenever sub-agent state changes mid-conversation.
            service = AgentService.get_instance(self)
            self_uuid = str(self.uuid)
            primary_uuid = str(service.coder.uuid)
            self_name = service.get_agent_name(self) or "primary"
            result += f"- Agent: {self_name} ({self_uuid}) [self]\n"
            # Workflow agents run in an isolated tree and must not see the
            # primary agent (nor it them).
            if AgentTree.is_visible(self_uuid, primary_uuid):
                result += f"- Primary agent: primary ({primary_uuid})\n"
            if self.repo:
                try:
                    rel_repo_dir = self.repo.get_rel_repo_dir()
                    num_files = len(self.repo.get_tracked_files())
                    result += f"- Git repository: {rel_repo_dir} with {num_files:,} files\n"
                except Exception:
                    result += "- Git repository: active but details unavailable\n"
            else:
                result += "- Git repository: none\n"

            if self.mcp_manager and self.mcp_manager.connected_servers:
                num_mcp_servers = len(self.mcp_manager.connected_servers)
                result += f"- Connected MCP servers: {num_mcp_servers}\n"
            return wrap_context("environment_info", result)
        except Exception as e:
            self.io.tool_error(f"Error generating environment info: {str(e)}")
            return None

    async def process_tool_calls(self, tool_call_response):
        """
        Track tool usage before calling the base implementation.
        """

        await self.auto_save_session()
        self.last_round_tools = []
        self.turn_count += 1

        if self.partial_response_tool_calls:
            for tool_call in self.partial_response_tool_calls:
                tool_name = getattr(tool_call.function, "name", None)
                tool_call_copy = tool_call_to_dict(copy_tool_call(tool_call))
                if "id" in tool_call_copy:
                    del tool_call_copy["id"]

                if tool_name:
                    self.last_round_tools.append(tool_name)
                    content = (
                        str(self.partial_response_content) if self.partial_response_content else ""
                    )
                    tool_call_str = str(tool_call_copy)
                    tool_vector = create_bigram_vector((tool_call_str, content))
                    tool_vector_norm = normalize_vector(tool_vector)
                    self.tool_call_vectors.append(tool_vector_norm)
        if self.last_round_tools:
            self.tool_usage_history += self.last_round_tools
            self.tool_usage_history = list(filter(None, self.tool_usage_history))
        if len(self.tool_usage_history) > self.tool_usage_retries:
            self.tool_usage_history.pop(0)
        if len(self.tool_call_vectors) > self.max_tool_vector_history:
            self.tool_call_vectors.pop(0)

        # Ensure we call base implementation to trigger execution of all tools (native + extracted)
        return await super().process_tool_calls(tool_call_response)

    async def _execute_local_tools(self, tool_calls_list):
        """Execute local tools via ToolRegistry."""
        tool_responses = []
        used_write_tool = False

        for tool_call in tool_calls_list:
            tool_name = tool_call.function.name
            result_message = ""
            self.io.tool_call_event(tool_call.id, "in_progress")
            try:
                if responses.unprefix_tool_name(tool_name)[1].lower() in self.write_tools:
                    used_write_tool = True

                args_string = tool_call.function.arguments.strip()
                parsed_args_list = []

                if not await HookIntegration.call_pre_tool_hooks(self, tool_name, args_string):
                    tool_responses.append(
                        {
                            "role": "tool",
                            "tool_call_id": tool_call.id,
                            "content": "Tool Request Aborted.",
                        }
                    )
                    continue

                if args_string:
                    parsed = responses.parse_tool_arguments(args_string)
                    if isinstance(parsed, dict) and "@error" in parsed:
                        self.io.tool_warning(
                            f"Malformed JSON arguments in tool {tool_name}: {parsed['@error']}"
                        )
                        tool_responses.append(
                            {
                                "role": "tool",
                                "tool_call_id": tool_call.id,
                                "content": (
                                    f"Malformed JSON arguments in tool {tool_name}: {parsed['@error']}"
                                ),
                            }
                        )
                        continue
                    parsed_args_list = [parsed]

                if not parsed_args_list and not args_string:
                    parsed_args_list.append({})
                all_results_content = []
                norm_tool_name = ToolRegistry.normalize_tool_name(tool_name)
                tasks = []
                if norm_tool_name in ToolRegistry.get_registered_tools():
                    tool_module = ToolRegistry.get_tool(norm_tool_name)
                    for params in parsed_args_list:
                        result = tool_module.process_response(self, params)
                        if asyncio.iscoroutine(result):
                            tasks.append(result)
                        else:
                            tasks.append(asyncio.to_thread(lambda: result))
                else:
                    all_results_content.append(f"Error: Unknown tool name '{tool_name}'")
                if tasks:

                    async def gather_and_await():
                        return await asyncio.gather(*tasks, return_exceptions=True)

                    task_results, interrupted = await interruptible(
                        gather_and_await(), self.interrupt_event
                    )

                    if interrupted:
                        self.io.tool_warning("Tool execution interrupted.")
                        all_results_content.append("Tool execution interrupted by user.")
                    elif task_results:
                        for res in task_results:
                            if isinstance(res, Exception):
                                all_results_content.append(f"Error in tool execution: {res}")
                            else:
                                all_results_content.append(str(res))

                if not await HookIntegration.call_post_tool_hooks(
                    self, tool_name, args_string, "\n\n".join(all_results_content)
                ):
                    tool_responses.append(
                        {
                            "role": "tool",
                            "tool_call_id": tool_call.id,
                            "content": "Tool Response Redacted.",
                        }
                    )
                    continue

                result_message = "\n\n".join(all_results_content)
            except Exception as e:
                self.model_kwargs = {}
                result_message = f"Error executing {tool_name}: {e}"
                self.io.tool_error(
                    f"Error during {tool_name} execution: {e}\n{traceback.format_exc()}"
                )
            tool_responses.append(
                {"role": "tool", "tool_call_id": tool_call.id, "content": result_message}
            )

        if self.auto_lint and used_write_tool:
            edited = list(self.files_edited_by_tools)
            lint_coro = self.lint_edited(edited, show_output=False)
            lint_errors, interrupted = await interruptible(lint_coro, self.interrupt_event)
            if interrupted:
                # Abort the turn with CancelledError, which the linear run loop
                # handles by re-prompting for input. KeyboardInterrupt is a
                # BaseException that would escape the worker's event loop and
                # leave it unable to accept further prompts.
                raise asyncio.CancelledError("Interrupted during linting")

            has_errors = False

            if self.lint_outcome is False:
                has_errors = True

            self.lint_outcome = not lint_errors

            if lint_errors:
                lint_errors = lint_errors.replace(
                    "# Fix any linting errors below, if possible.",
                    "# Fix the linting errors below, and then continue with your task.",
                    1,
                )
                lint_hash = xxhash.xxh3_128_hexdigest(lint_errors.encode("utf-8", errors="replace"))
                ConversationService.get_manager(self).add_message(
                    message_dict=dict(role="user", content=lint_errors),
                    tag=MessageTag.LINT,
                    hash_key=("lint_errors", "agent", lint_hash),
                )
                ConversationService.get_manager(self).queue_message(
                    message_dict=dict(
                        role="user", content="Please address the latest linting errors."
                    ),
                    tag=MessageTag.LINT,
                    hash_key=("lint_errors", "agent", lint_hash, "cta"),
                    promotion=ConversationService.get_manager(self).DEFAULT_TAG_PROMOTION_VALUE,
                    mark_for_demotion=1,
                )
            else:
                if has_errors:
                    ConversationService.get_manager(self).add_message(
                        message_dict=dict(
                            role="user",
                            content=wrap_context(
                                "linting_confirmation",
                                "All linting errors resolved.",
                            ),
                        ),
                        tag=MessageTag.LINT,
                        hash_key=("lint_errors", "agent", str(time.monotonic_ns())),
                    )

        return tool_responses

    async def _execute_mcp_tools(self, server, tool_calls):
        """Execute MCP tools via LiteLLM."""
        tool_responses = []
        for tool_call in tool_calls:
            # Use existing _execute_mcp_tool logic
            result = await self._execute_mcp_tool(
                server,
                tool_call.function.name,
                responses.parse_tool_arguments(tool_call.function.arguments),
            )
            tool_responses.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "content": str(result),
                }
            )
        return tool_responses

    def get_active_model(self):
        if self.main_model.agent_model:
            return self.main_model.agent_model

        return self.main_model

    async def generate(self, user_message, preproc):
        """Run generation, then reap sub-agents once this agent is done.

        Reaping here instead of inside the ``Yield`` tool keeps a sub-agent's
        output container alive until after the turn's output has been emitted,
        so late output is not routed to the primary agent's panel.
        """
        try:
            return await super().generate(user_message, preproc)
        finally:
            await self._reap_finished_sub_agents()

    async def reply_completed(self):
        """Process the completed response from the LLM.

        This handles:
        1. SEARCH/REPLACE blocks (Edit format)
        2. Tool execution follow-up (Reflections)

        Tool extraction and execution is now handled in BaseCoder.consolidate_chunks
        and BaseCoder.process_tool_calls respectively.

        Returns:
            True when the turn is complete and no further work is needed.
            False when the turn is not complete; ``reflected_message`` has been
            set so the caller starts another turn.
        """
        content = self.partial_response_content
        tool_calls_found = bool(self.partial_response_tool_calls)

        # 1. Handle Tool Execution Follow-up (Reflection)
        if self.agent_finished:
            await self._reap_finished_sub_agents()
            self.tool_usage_history = []
            self.tool_call_vectors = []
            self.reflected_message = None
            if self.files_edited_by_tools:
                _ = await self.auto_commit(self.files_edited_by_tools)

            return True

        # 2. Check for unfinished and recently finished background commands
        background_commands = BackgroundCommandManager.list_background_commands()

        # Get command timeout from agent_config
        command_timeout = int(self.agent_config.get("command_timeout", 30))

        # Check for unfinished commands
        unfinished_commands = [
            cmd_key
            for cmd_key, cmd_info in background_commands.items()
            if cmd_info.get("running", False)
        ]

        # Check for recently finished commands (within last command_timeout seconds)
        current_time = time.time()
        recently_finished_commands = [
            cmd_key
            for cmd_key, cmd_info in background_commands.items()
            if not cmd_info.get("running", False)
            and cmd_info.get("end_time")
            and cmd_info.get("consumed_at") is None
            and (current_time - cmd_info["end_time"]) < command_timeout * 4
        ]

        if unfinished_commands and not self.agent_finished:
            waiting_msg = (
                f"⏱️ Waiting for {len(unfinished_commands)} background command(s) to complete..."
            )
            self.reflected_message = wrap_context(
                "background_commands",
                f"⏱️ Waiting for {len(unfinished_commands)} background command(s) to"
                " complete...\nPlease yield with a timeout if you need the outputs of this"
                " command for your current task or stop the command if you started it and"
                " its outputs are no longer necessary",
            )
            self.io.tool_output(waiting_msg)
            sleep_coro = asyncio.sleep(command_timeout / 2)
            _res, interrupted = await interruptible(sleep_coro, self.interrupt_event)
            if interrupted:
                # Use CancelledError (not KeyboardInterrupt) so the interrupt
                # stays inside the worker loop and re-prompts, matching the
                # lint interrupt path above.
                raise asyncio.CancelledError("Interrupted while waiting for background commands")
            return False

        # Check for recently finished commands that need reflection
        if recently_finished_commands and not self.agent_finished:
            self.reflected_message = True
            return False

        # 3. If no content and no tools, we might be done or just empty response
        if (not content or not content.strip()) and not tool_calls_found:
            if (
                self.is_meaningful_reasoning(self.partial_response_reasoning_content)
                and self.num_reflections < self.max_reflections
            ):
                self.reflected_message = wrap_context(
                    "empty_response",
                    "You produced reasoning but no visible reply and no tool calls."
                    " Continue by replying to the user with your answer or calling the"
                    " appropriate tool.",
                )
                return False

            if len(self.tool_usage_history) > self.tool_usage_retries:
                self.tool_usage_history = []

            return True

        # 4. If we have called no tools (e.g. the first message)
        # Allow early exiting
        # If a model forgets a tool call, replay the request instead of stopping early
        if self.tool_call_vectors:
            if content and not tool_calls_found and self.num_reflections < self.max_reflections:
                # A text-only response with every todo item checked off is a
                # conclusion, so let the turn end instead of prompting for more work.
                if not self._todo_list_is_complete():
                    self.reflected_message = wrap_context(
                        "yield_check",
                        "No tools called, did you mean to yield? If not, please continue with your task.",
                    )
                    return False

        if tool_calls_found and self.num_reflections < self.max_reflections:
            self.tool_call_count = 0
            self.files_added_in_exploration = set()
            cur_messages = ConversationService.get_manager(self).get_messages_dict(MessageTag.CUR)
            original_question = "Please continue your exploration and provide a final answer."
            if cur_messages:
                for msg in reversed(cur_messages):
                    if msg["role"] == "user":
                        original_question = msg["content"]
                        break

            # Construct reflection prompt
            next_prompt_parts = []
            next_prompt_parts.append(
                "I have processed the results of the previous tool calls. Let me analyze them"
                " and continue working towards your request."
            )
            next_prompt_parts.append(
                "\nI will proceed based on the tool results and updated context."
            )
            next_prompt_parts.append(f"\nYour original question was: {original_question}")
            self.reflected_message = wrap_context("reflection", "\n".join(next_prompt_parts))
            self.io.tool_output("Continuing exploration...")
            return False

        if self.files_edited_by_tools:
            saved_message = await self.auto_commit(self.files_edited_by_tools)
            if not saved_message and hasattr(self.gpt_prompts, "files_content_gpt_edits_no_repo"):
                saved_message = self.gpt_prompts.files_content_gpt_edits_no_repo

        self.tool_call_count = 0
        self.files_added_in_exploration = set()
        self.files_edited_by_tools = set()
        return True

    async def hot_reload(self):
        if self.hot_reload_enabled:
            self.skills_manager.hot_reload()

    def _get_repetitive_tools(self):
        """
        Identifies repetitive tool usage patterns from rounds of tool calls.
        """
        history_len = len(self.tool_usage_history)
        if history_len < 1:
            return set()

        similarity_repetitive_tools = self._get_repetitive_tools_by_similarity()

        if self.last_round_tools:
            last_round_has_write = any(
                responses.unprefix_tool_name(tool)[1].lower() in self.write_tools
                for tool in self.last_round_tools
            )
            if last_round_has_write:
                # Remove half of the history when a write tool is used
                half = len(self.tool_usage_history) // 2
                self.tool_usage_history = self.tool_usage_history[half:]
                self.tool_call_vectors = self.tool_call_vectors[half:]

        # Filter to only include tools in read_tools or write_tools
        return {
            tool
            for tool in similarity_repetitive_tools
            if responses.unprefix_tool_name(tool)[1].lower() in self.read_tools
            or responses.unprefix_tool_name(tool)[1].lower() in self.write_tools
        }

    def _get_repetitive_tools_by_similarity(self):
        """
        Identifies repetitive tool usage patterns using cosine similarity and windowed patterns.
        """
        if not self.tool_usage_history or len(self.tool_call_vectors) < 2:
            return set()

        repetitive_tools = set()
        latest_vector = self.tool_call_vectors[-1]
        similarity_triggered = False

        # Store similarity scores by index (similarity between latest vector and each historical vector)
        similarity_scores = []

        # 1. Similarity-based detection
        for i, historical_vector in enumerate(self.tool_call_vectors[:-1]):
            similarity = cosine_similarity(latest_vector, historical_vector)
            similarity_scores.append(similarity)

            # Flag immediately if similarity is very high (> 0.99)
            if similarity > 0.99:
                if i < len(self.tool_usage_history):
                    repetitive_tools.add(self.tool_usage_history[i])

            # Standard similarity threshold triggers windowed check
            elif similarity >= self.tool_similarity_threshold:
                similarity_triggered = True

        # 2. Windowed pattern detection (window size 3)
        # Only runs if similarity threshold was met or high similarity was found
        if similarity_triggered or repetitive_tools:
            window_size = 3
            if len(self.tool_usage_history) >= window_size * 2:
                latest_window = tuple(self.tool_usage_history[-window_size:])
                latest_window_vectors = self.tool_call_vectors[-window_size:]

                for i in range(len(self.tool_usage_history) - (window_size * 2) + 1):
                    historical_window = tuple(self.tool_usage_history[i : i + window_size])
                    historical_window_vectors = self.tool_call_vectors[i : i + window_size]

                    if latest_window == historical_window:
                        # Check if at least one tool in the window has similarity above threshold
                        # We compare each tool in the historical window with its counterpart in the latest window
                        window_has_high_similarity = False
                        for j in range(window_size):
                            # Compare historical tool at position i+j with latest tool at position -window_size+j
                            hist_idx = i + j
                            latest_idx = -window_size + j

                            if hist_idx < len(self.tool_call_vectors) and latest_idx < 0:
                                similarity = cosine_similarity(
                                    historical_window_vectors[j], latest_window_vectors[j]
                                )
                                if similarity >= self.tool_similarity_threshold:
                                    window_has_high_similarity = True
                                    break

                        if window_has_high_similarity:
                            repetitive_tools.update(latest_window)

        return repetitive_tools

    def _generate_tool_context(self, repetitive_tools):
        """
        Generate a context message for the LLM about recent tool usage.
        """
        if not self.tool_usage_history:
            return ""

        if not hasattr(self, "_last_repetitive_warning_turn"):
            self._last_repetitive_warning_turn = 0
            self._last_repetitive_warning_severity = 0

        context_parts = []
        context_parts.append("## Turn and Tool Call Statistics")
        context_parts.append(f"- Current turn: {self.turn_count + 1}")
        context_parts.append(f"- Total tool calls this turn: {self.num_tool_calls}")
        context_parts.append("\n\n")
        context_parts.append("## Recent Tool Usage History")

        if len(self.tool_usage_history) > 10:
            recent_history = self.tool_usage_history[-20:]
            context_parts.append("(Showing last 20 tools)")
        else:
            recent_history = self.tool_usage_history
        for i, tool in enumerate(recent_history, 1):
            context_parts.append(f"{i}. {tool}")

        context_parts.append("\n\n")
        repetition_warning = None

        if repetitive_tools:
            default_temp = (
                float(self.get_active_model().use_temperature)
                if isinstance(self.get_active_model().use_temperature, (int, float, str))
                else 1
            )
            default_fp = 0

            if not self.model_kwargs:
                self.model_kwargs = {
                    "temperature": default_temp + 2**-5,
                    "frequency_penalty": default_fp + 2**-5,
                    # "presence_penalty": 0.1,
                }
            else:
                temperature = nested.getter(self.model_kwargs, "temperature", default_temp)
                freq_penalty = nested.getter(self.model_kwargs, "frequency_penalty", default_fp)

                self.model_kwargs["temperature"] = temperature + 2**-5
                self.model_kwargs["frequency_penalty"] = freq_penalty + 2**-5

                if random.random() < 0.2:
                    self.model_kwargs["temperature"] = max(
                        default_temp,
                        temperature - 2**-4,
                    )
                    self.model_kwargs["frequency_penalty"] = max(
                        default_fp,
                        freq_penalty - 2**-4,
                    )

            self.model_kwargs["temperature"] = max(
                0, min(nested.getter(self.model_kwargs, "temperature", default_temp), 1)
            )

            self.model_kwargs["frequency_penalty"] = max(
                0, min(nested.getter(self.model_kwargs, "frequency_penalty", default_fp), 1)
            )

            # One twentieth of the time, just straight reset the randomness
            if random.random() < 0.05:
                self.model_kwargs = {}

            if self.turn_count - self._last_repetitive_warning_turn > 1:
                self._last_repetitive_warning_turn = self.turn_count
                self._last_repetitive_warning_severity += 1

            repetition_warning = (
                "## Repetition Detected\nYou have used the following tools repetitively:"
                f" {', '.join([f'`{t}`' for t in repetitive_tools])}.\nDo not repeat the same"
                " parameters for these tools in your next turns. Prioritize editing.\n"
            )

            if self._last_repetitive_warning_severity > 5:
                self._last_repetitive_warning_severity = 0

                fruit = random.choice(
                    [
                        "an apple",
                        "a banana",
                        "a cantaloupe",
                        "a cherry",
                        "a honeydew",
                        "an orange",
                        "a mango",
                        "a pomegranate",
                        "a watermelon",
                    ]
                )
                animal = random.choice(
                    [
                        "a bird",
                        "a bear",
                        "a cat",
                        "a deer",
                        "a dog",
                        "an elephant",
                        "a fish",
                        "a fox",
                        "a monkey",
                        "a rabbit",
                    ]
                )
                verb = random.choice(
                    [
                        "absorbing",
                        "becoming",
                        "creating",
                        "dreaming of",
                        "eating",
                        "fighting with",
                        "playing with",
                        "painting",
                        "smashing",
                        "writing a song about",
                    ]
                )

                repetition_warning += (
                    "## CRITICAL: Execution Loop Detected\nYou may be stuck in a cycle. To break"
                    " the exploration loop and continue making progress, please do the"
                    " following:\n1. **Analyze**: Summarize your findings. Describe how you can"
                    " stop repeating yourself and make progress.2. **Reframe**: To help with"
                    f" creativity, include a 2-sentence story about {animal} {verb} {fruit} in your"
                    " thoughts.\n3. **Pivot**: Modify your current exploration strategy. Try"
                    " alternative methods. Prioritize editing.\n"
                )

            # context_parts.append(repetition_warning)
        else:
            self.model_kwargs = {}
            self._last_repetitive_warning_severity = min(
                self._last_repetitive_warning_severity - 1, 0
            )

        if repetition_warning:
            ConversationService.get_manager(self).queue_message(
                message_dict=dict(
                    role="user",
                    content=wrap_context("repetition", repetition_warning),
                ),
                tag=MessageTag.CUR,
                hash_key=("repetition", "agent"),
                mark_for_delete=0,
                promotion=ConversationService.get_manager(self).DEFAULT_TAG_PROMOTION_VALUE + 2,
                mark_for_demotion=1,
                force=True,
            )

        return wrap_context("tool_usage_history", "\n".join(context_parts))

    def _generate_write_context(self):
        if self.last_round_tools:
            last_round_has_write = any(
                responses.unprefix_tool_name(tool)[1].lower() in self.write_tools
                for tool in self.last_round_tools
            )
            if last_round_has_write:
                context_parts = [
                    "A file was just edited.",
                    "Review the diff to make sure that something of value was done.",
                    "Do not just leave placeholder content or partial implementations.",
                ]
                return wrap_context("tool_usage_history", "\n".join(context_parts))
        return ""

    def _add_file_to_context(self, file_path, explicit=False):
        """
        Helper method to add a file to context as read-only.

        Parameters:
        - file_path: Path to the file to add
        - explicit: Whether this was an explicit view command (vs. implicit through other tools)
        """
        abs_path = self.abs_root_path(file_path)
        rel_path = self.get_rel_fname(abs_path)
        if not os.path.isfile(abs_path):
            self.io.tool_output(f"⚠ File '{file_path}' not found", type="tool-result")
            return "File not found"
        if abs_path in self.abs_fnames:
            if explicit:
                self.io.tool_output(
                    f"🗀  File '{file_path}' already in context as editable", type="tool-result"
                )
                return "File already in context as editable"
            return "File already in context as editable"
        if abs_path in self.abs_read_only_fnames:
            if explicit:
                self.io.tool_output(
                    f"🗀  File '{file_path}' already in context as read-only", type="tool-result"
                )
                return "File already in context as read-only"
            return "File already in context as read-only"
        try:
            content = self.io.read_text(abs_path)
            if content is None:
                return f"Error reading file: {file_path}"
            if self.context_management_enabled:
                file_tokens = self.get_active_model().token_count(content)
                if file_tokens > self.large_file_token_threshold:
                    self.io.tool_output(
                        (
                            f"⚠ '{file_path}' is very large ({file_tokens} tokens). Use"
                            " /context-management to toggle truncation off if needed."
                        ),
                        type="tool-result",
                    )
            if abs_path in getattr(self, "abs_read_only_stubs_fnames", set()):
                self.abs_read_only_stubs_fnames.remove(abs_path)
            self.abs_read_only_fnames.add(abs_path)
            self.files_added_in_exploration.add(rel_path)
            if explicit:
                self.io.tool_output(
                    f"🗀  Viewed '{file_path}' (added to context as read-only)", type="tool-result"
                )
                return "Viewed file (added to context as read-only)"
            else:
                return "Added file to context as read-only"
        except Exception as e:
            self.io.tool_error(f"Error adding file '{file_path}' for viewing: {str(e)}")
            return f"Error adding file for viewing: {str(e)}"

    async def check_for_file_mentions(self, content):
        """
        Override parent's method to use our own file processing logic.

        Override parent's method to disable implicit file mention handling in agent mode.
        Files should only be added via explicit tool commands
        (`ManageResources`).
        """
        pass

    async def preproc_user_input(self, inp):
        """
        Override parent's method to wrap user input in a context block.
        This clearly delineates user input from other sections in the context window.
        """
        inp = await super().preproc_user_input(inp)
        inp = self.wrap_user_input(inp)

        BaseTool.clear_invocation_cache()
        ConversationService.get_chunks(self).reset_message_tracker()
        self.agent_finished = False
        self.turn_count = 0
        return inp

    def wrap_user_input(self, inp):
        if inp and not is_harness_message(inp, "user_input"):
            inp = wrap_context("user_input", inp)

        return inp

    def get_directory_structure(self):
        """
        Generate a structured directory listing of the project file structure.
        Returns a formatted string representation of the directory tree.
        """
        try:
            result = ""
            result += "## Project File Structure\n\n"
            result += (
                "Below is a snapshot of this project's file structure at the current time. "
                "It skips over .gitignore patterns."
            )
            Path(self.root)
            if self.repo:
                tracked_files = self.repo.get_tracked_files()
                untracked_files = []
                try:
                    untracked_output = self.repo.repo.git.status("--porcelain")
                    for line in untracked_output.splitlines():
                        if line.startswith("??"):
                            untracked_file = line[3:]
                            if not self.repo.ignored_file(untracked_file):
                                untracked_files.append(untracked_file)
                except Exception as e:
                    self.io.tool_warning(f"Error getting untracked files: {str(e)}")
                all_files = tracked_files + untracked_files
            else:
                all_files = []
                for path in Path(self.root).rglob("*"):
                    if path.is_file():
                        all_files.append(str(path.relative_to(self.root)))
            all_files = sorted(all_files)
            all_files = [
                f for f in all_files if not any(part.startswith(".cecli") for part in f.split("/"))
            ]
            tree = {}
            for file in all_files:
                parts = file.split("/")
                current = tree
                for i, part in enumerate(parts):
                    if i == len(parts) - 1:
                        if "." not in current:
                            current["."] = []
                        current["."].append(part)
                    else:
                        if part not in current:
                            current[part] = {}
                        current = current[part]

            def print_tree(node, prefix="- ", indent="  ", current_path=""):
                lines = []
                dirs = sorted([k for k in node.keys() if k != "."])
                for i, dir_name in enumerate(dirs):
                    lines.append(f"{prefix}{dir_name}/")
                    sub_lines = print_tree(
                        node[dir_name], prefix=prefix, indent=indent, current_path=dir_name
                    )
                    for sub_line in sub_lines:
                        lines.append(f"{indent}{sub_line}")
                if "." in node:
                    for file_name in sorted(node["."]):
                        lines.append(f"{prefix}{file_name}")
                return lines

            tree_lines = print_tree(tree, prefix="- ")
            result += "\n".join(tree_lines)
            return wrap_context("directoryStructure", result)
        except Exception as e:
            self.io.tool_error(f"Error generating directory structure: {str(e)}")
            return None

    def get_todo_list(self):
        """
        Generate a todo list context block from the todo.txt file.
        Returns formatted string with the current todo list or None if empty/not present.
        """
        try:
            todo_file_path = self.local_agent_folder("todo.txt")
            abs_path = self.abs_root_path(todo_file_path)
            import os

            if not os.path.isfile(abs_path):
                return wrap_context(
                    "todo_list",
                    "Todo list does not exist. Please update it with the `UpdateTodoList` tool.",
                )
            content = self.io.read_text(abs_path)
            if content is None or not content.strip():
                return None

            current_tasks = "\n".join(self.current_tasks)
            result = ""
            result += "## Current Active Tasks\n\n"
            result += f"```{current_tasks}```\n"
            return wrap_context("todo_list", result)
        except Exception as e:
            self.io.tool_error(f"Error generating todo list context: {str(e)}")
            return None

    def get_creator_requirements_context(self):
        """List importable packages for creator-written tools and commands.

        Only emitted for creator-mode agents. Lists top-level modules from the
        Python environment that is actually running cecli, regardless of the
        project's requirements files.
        """
        from cecli.helpers.creator import requirements

        config = getattr(self, "agent_config", {}) or {}
        if not (config.get("creator_mode") or config.get("allow_external_paths")):
            return None

        discovery = requirements.packages_context()
        if not discovery:
            return None

        environment, packages = discovery

        result = "## Available Python Packages\n\n"
        result += (
            f"Top-level modules installed in the {environment} environment running cecli "
            "are importable by custom tools and custom commands. Distribution names may "
            "differ from import names:\n\n"
        )
        for start in range(0, len(packages), 8):
            result += "- " + ", ".join(packages[start : start + 8]) + "\n"

        return wrap_context("creator_requirements", result)

    def get_skills_context(self):
        """
        Generate a context block for available skills.

        Returns:
            Formatted context block string or None if no skills available
        """
        if not self.skills_manager:
            return None
        try:
            return self.skills_manager.get_skills_context()
        except Exception as e:
            self.io.tool_error(f"Error generating skills context: {str(e)}")
            return None

    def get_skills_content(self):
        """
        Generate a context block with the actual content of loaded skills.

        Returns:
            Formatted context block string with skill contents or None if no skills available
        """
        if not self.skills_manager:
            return None
        try:
            return self.skills_manager.get_skills_content()
        except Exception as e:
            self.io.tool_error(f"Error generating skills content context: {str(e)}")
            return None

    def get_browser_automation_context(self):
        """
        Generate a brief browser-harness usage context block.

        Returns None when browser-harness is not installed.
        """
        from cecli.helpers.browser import is_browser_harness_available

        if not is_browser_harness_available():
            return None

        result = "## Browser Automation\n\n"
        result += (
            "`browser-harness` drives a real Chrome/Chromium browser"
            " over the Chrome DevTools Protocol (CDP)."
            " It reads the Python program from stdin;"
            " Run `browser-harness --help` for more information.\n\n"
        )
        result += AgentCoder._browser_harness_example()

        return wrap_context("browser_automation", result)

    @staticmethod
    def _browser_harness_example():
        """Return a browser-harness invocation for the shell that will run it.

        Only bash has here-documents, so the example depends on which shell
        actually executes the command: a bash heredoc on POSIX, a PowerShell
        here-string when PowerShell is in control, and a pipeline under
        cmd.exe. ``get_windows_parent_process_name`` is the same signal
        ``run_cmd`` uses to decide whether a Windows command runs under
        PowerShell, so the example matches real execution semantics.

        A here-string cannot be nested inside ``powershell -Command "..."``
        (PowerShell reports a missing ``'@`` terminator), so the cmd.exe form
        pipes single-quoted strings instead of using a file or a heredoc.
        """
        if platform.system() != "Windows":
            return "```bash\nbrowser-harness <<'PY'\nprint(page_info())\nPY\n```"

        if get_windows_parent_process_name() in ("pwsh.exe", "powershell.exe"):
            return "```powershell\n" "@'\n" "print(page_info())\n" "'@ | browser-harness\n" "```"

        return (
            "```bat\n"
            "rem One-line program:\n"
            "echo print(page_info()) | browser-harness\n"
            "rem Multi-line program (one quoted string per line):\n"
            "powershell -NoProfile -Command \"'import os','print(os.getcwd())' |"
            ' browser-harness"\n'
            "```"
        )

    def get_app_automation_context(self):
        """
        Generate a brief app-harness usage context block.

        Returns None when app-harness and its bridge are not installed.
        """
        from cecli.helpers.app_harness import is_app_harness_available

        if not is_app_harness_available():
            return None

        result = "## App Automation\n\n"
        result += (
            "`app-harness` drives native desktop apps through the accessibility tree."
            " Reads Python from stdin to script these interfaces."
            " Run `app-harness --help` for more information. \n\n"
        )
        result += AgentCoder._app_harness_example()

        return wrap_context("app_automation", result)

    @staticmethod
    def _app_harness_example():
        """Return an app-harness invocation for the shell that will run it."""
        from cecli.helpers.app_harness.interop import is_wsl

        if platform.system() != "Windows":
            host_flag = "--host windows " if platform.system() == "Linux" and is_wsl() else ""
            return (
                "```bash\n"
                f"app-harness {host_flag}--window \"<title>\" - <<'PY'\n"
                "print(windows())\n"
                "PY\n"
                "```"
            )

        if get_windows_parent_process_name() in ("pwsh.exe", "powershell.exe"):
            return (
                "```powershell\n"
                "@'\n"
                "print(windows())\n"
                '\'@ | app-harness --window "<title>" -\n'
                "```"
            )

        return (
            "```bat\n"
            "rem One-line program:\n"
            'echo print(windows()) | app-harness --window "<title>" -\n'
            "rem Multi-line program (one quoted string per line):\n"
            "powershell -NoProfile -Command \"'import os','print(os.getcwd())' |"
            ' app-harness --window "<title>" -"\n'
            "```"
        )

    def get_servers_context(self):
        """
        Generate a context block for available MCP servers.

        Categorizes servers as:
        - Active: Connected and passing includelist/excludelist filters
        - Inactive: Connected but filtered out by includelist/excludelist
        - Available (Disconnected): Managed but not currently connected

        Returns:
            Formatted context block string or None if no servers available
        """
        try:
            if not self.mcp_manager:
                return None

            all_servers = self.mcp_manager.servers
            connected_servers = self.mcp_manager.connected_servers
            connected_server_names = {s.name for s in connected_servers}

            if not all_servers:
                return None

            # Apply registered_servers filtering to determine active vs inactive
            incl = self.registered_servers.get("included", set())
            excl = self.registered_servers.get("excluded", set())

            active_servers = []
            inactive_servers = []
            for server in connected_servers:
                name = server.name
                if incl and name not in incl:
                    inactive_servers.append(name)
                elif name in excl:
                    inactive_servers.append(name)
                else:
                    active_servers.append(name)

            # Servers managed but not currently connected
            disconnected_servers = [
                server.name for server in all_servers if server.name not in connected_server_names
            ]

            result = "## Connected MCP Servers\n\n"

            if active_servers:
                result += f"Active ({len(active_servers)}):\n"
                for name in sorted(active_servers):
                    result += f"- {name}\n"
                result += "\n"

            if inactive_servers:
                result += f"Inactive (Filtered) ({len(inactive_servers)}):\n"
                for name in sorted(inactive_servers):
                    result += f"- {name}\n"
                result += "\n"

            if disconnected_servers:
                result += f"Available (Disconnected) ({len(disconnected_servers)}):\n"
                for name in sorted(disconnected_servers):
                    result += f"- {name}\n"
                result += "\n"

            if not active_servers and not inactive_servers and not disconnected_servers:
                result += "No MCP servers currently available.\n\n"

            return wrap_context("servers", result)
        except Exception as e:
            self.io.tool_error(f"Error generating servers context: {str(e)}")
            return None

    def get_orchestration_context(self):
        """
        Generate a context block for the Script tool if allowed.

        Only returns content if ``allow_scripting`` is enabled in the agent config.
        """

        try:
            from cecli.helpers.orchestration import build_orchestration_context_block

            return build_orchestration_context_block(self.agent_config)
        except Exception as e:
            self.io.tool_error(f"Error generating orchestration context: {str(e)}")
            return None

    def get_sub_agents_context(self):
        """
        Generate a context block for registered sub-agents.
        Only shown for primary coders (no parent_uuid).

        Returns:
            Formatted context block string with sub-agent names and descriptions,
            or None if no sub-agents are registered or if called from a sub-agent.
        """
        if hasattr(self, "parent_uuid") and self.parent_uuid:
            return None
        try:
            registry = AgentService.get_registry()
            # Workflow agents live in isolated trees; the primary must not see
            # them as delegatable sub-agent types.
            registry = {
                name: config for name, config in registry.items() if not name.startswith("wf:")
            }
            if not registry:
                return None

            result = "## Available Sub-Agents\n\n"
            result += f"Found {len(registry)} registered sub-agent(s) types:\n\n"

            for name, config in sorted(registry.items()):
                result += f"**{name}**:\n"
                desc = config.metadata.get("description", "")
                if desc:
                    result += f"{desc}\n"
                result += "\n"

            result += "Use the `Delegate` tool with the sub-agent type to delegate tasks.\n"
            result += "Use the `Yield` tool to wait for responses for all child sub agents.\n"
            return wrap_context("sub_agents", result)
        except Exception as e:
            self.io.tool_error(f"Error generating sub-agents context: {str(e)}")
            return None

    def get_sub_agent_states(self):
        """Get the state of all active sub-agents.

        Returns a formatted context block listing each active sub-agent as
        ``{name} ({uuid}, {status})`` bullets, for both dependent children and
        independent sub-agents. The independent ones are those reachable via
        the ``Broadcast`` tool.

        Finished/errored sub-agents are excluded. Agents inside a workflow tree
        see every active agent in that tree rather than only their own children.
        Returns None if there are no active sub-agents, if enhanced context is
        disabled, or if the caller is a sub-agent without nested delegation
        enabled.

        The primary agent and calling agent's own identity are deliberately not
        included here — they live in ``get_environment_info()`` (a static block)
        so they don't re-inject and churn the conversation when sub-agent state
        changes.

        This is used by ConversationChunks.add_sub_agent_states() to provide
        the model with visibility into active sub-agent states.
        """

        # Sub-agents should only see sub-agent states when nested delegation is enabled
        if hasattr(self, "parent_uuid") and self.parent_uuid:
            if not self.agent_config.get("allow_nested_delegation", False):
                return None

        try:
            service = AgentService.get_instance(self)

            from cecli.helpers.agents.service import SubAgentStatus

            originator_uuid = str(self.uuid)
            visible_uuids = AgentTree.get_visible_uuids(originator_uuid)
            workflow_root = AgentTree.get_workflow_root(originator_uuid)

            if workflow_root is not None:
                # Inside a workflow tree, every active agent in that tree is
                # visible: the workflow root, its children and their descendants.
                dependent_children = [
                    info
                    for info in service.sub_agents.values()
                    if str(info.coder.uuid) != originator_uuid
                    and str(info.coder.uuid) in visible_uuids
                    and not info.detached
                    and info.status not in (SubAgentStatus.FINISHED, SubAgentStatus.ERROR)
                ]
                independent_agents = []
            else:
                # Outside a workflow tree, dependent agents are the coder's
                # direct children; independent agents are the others reachable
                # through Broadcast in the same visibility domain.
                children = service.get_children(self)
                dependent_children = [
                    info
                    for info in children
                    if not info.independent
                    and not info.detached
                    and str(info.coder.uuid) in visible_uuids
                    and info.status not in (SubAgentStatus.FINISHED, SubAgentStatus.ERROR)
                ]

                dependent_uuids = {info.coder.uuid for info in dependent_children}
                independent_agents = []
                seen = set()
                for info in service.sub_agents.values():
                    if (
                        info.independent
                        and not info.detached
                        and str(info.coder.uuid) != originator_uuid
                        and str(info.coder.uuid) in visible_uuids
                        and info.status not in (SubAgentStatus.ERROR,)
                        and info.coder.uuid not in dependent_uuids
                        and info.coder.uuid not in seen
                    ):
                        seen.add(info.coder.uuid)
                        independent_agents.append(info)

            if not dependent_children and not independent_agents:
                return None

            result = ""
            result += f"Found {len(dependent_children) + len(independent_agents)} existing sub-agent(s):\n\n"

            if dependent_children:
                result += "## Child Sub-Agent Instances\n"

                for info in dependent_children:
                    line = f"- {info.name} ({info.coder.uuid}, {info.status.value})"
                    if info.error:
                        line += f" - Error: {info.error}"
                    result += line + "\n"

                result += "\n"

            if independent_agents:
                result += "## Independent Sub-Agent Instances\n"

                for info in independent_agents:
                    line = f"- {info.name} ({info.coder.uuid}, {info.status.value})"
                    if info.error:
                        line += f" - Error: {info.error}"
                    result += line + "\n"

                result += "\n"

            result += (
                "Communicate bi-directionally with these sub-agents using the "
                "`Broadcast` tool:\n\n"
            )

            return wrap_context("sub_agent_states", result)

        except Exception as e:
            self.io.tool_error(f"Error generating sub-agent states: {str(e)}")
            return None

    def get_background_command_output(self):
        """
        Get background command output to append after the main message.

        Emits a roster of active commands (keeping command keys in context)
        plus any new incremental output. Output that has been paged to disk is
        advertised by command key and read on demand through ``ManageResources``
        paging.
        """
        command_info = {
            command_key: info
            for command_key, info in BackgroundCommandManager.list_background_commands().items()
            if info.get("consumed_at") is None
        }

        if not command_info:
            return ""

        new_outputs = {}
        for command_key in command_info:
            output = BackgroundCommandManager.get_new_command_output(command_key)
            if output.strip():
                new_outputs[command_key] = output

        output = "--- Background Commands Output ---\n"
        output += "Commands:\n"

        paged_keys = []
        for command_key, info in sorted(command_info.items()):
            status = "running" if info.get("running", False) else "finished"
            pages = info.get("pages", 0)
            page_note = f"pages 1-{pages}" if pages else "no pages yet"
            output += (
                f"- {command_key} [{status}] `{info.get('command', command_key)}`"
                f" — {info.get('total_chars', 0):,} chars, {page_note}\n"
            )
            if pages:
                paged_keys.append(command_key)

        for command_key, cmd_output in new_outputs.items():
            output += f"\nNew output ({command_key}):\n{cmd_output}\n"

        if paged_keys:
            output += "\nPaged output is available via `ManageResources` (up to 3 pages):\n"
            for command_key in paged_keys:
                output += f'{{"paging": [{{"target": "{command_key}", "page": 1}}]}}\n'

        # Clean up stale (finished) background commands after reading their output
        # Mark finished commands consumed so they stay out of future injections
        # while remaining visible to the CLI pane until their TTL expires.
        for command_key, info in command_info.items():
            if not info.get("running", False):
                BackgroundCommandManager.mark_consumed(command_key)
        return output

    def get_background_command_state(self):
        """
        Return a lightweight status snapshot of tracked background commands.

        Maps each command key to its running state and page count so the
        injection layer can detect finish and page-flush transitions cheaply
        without consuming any output.
        """
        command_info = BackgroundCommandManager.list_background_commands()

        return {
            key: {
                "running": bool(info.get("running", False)),
                "pages": info.get("pages", 0),
            }
            for key, info in command_info.items()
        }

    def get_git_status(self):
        """
        Generate a git status context block for repository information.
        Returns a formatted string with git branch, status, and recent commits.
        """
        if not self.repo:
            return None
        try:
            result = ""
            result += "## Git Repository Status\n\n"
            result += "This is a snapshot of the git status at the current time.\n"
            try:
                current_branch = self.repo.repo.active_branch.name
                result += f"Current branch: {current_branch}\n\n"
            except Exception:
                result += "Current branch: (detached HEAD state)\n\n"
            main_branch = None
            try:
                for branch in self.repo.repo.branches:
                    if branch.name in ("main", "master"):
                        main_branch = branch.name
                        break
                if main_branch:
                    result += f"Main branch (you will usually use this for PRs): {main_branch}\n\n"
            except Exception:
                pass
            result += "Status:\n"
            try:
                status = self.repo.repo.git.status("--porcelain")
                if status:
                    status_lines = status.strip().split("\n")
                    staged_added = []
                    staged_modified = []
                    staged_deleted = []
                    unstaged_modified = []
                    unstaged_deleted = []
                    untracked = []
                    for line in status_lines:
                        if len(line) < 4:
                            continue
                        status_code = line[:2]
                        file_path = line[3:]
                        if any(part.startswith(".cecli") for part in file_path.split("/")):
                            continue
                        if status_code[0] == "A":
                            staged_added.append(file_path)
                        elif status_code[0] == "M":
                            staged_modified.append(file_path)
                        elif status_code[0] == "D":
                            staged_deleted.append(file_path)
                        if status_code[1] == "M":
                            unstaged_modified.append(file_path)
                        elif status_code[1] == "D":
                            unstaged_deleted.append(file_path)
                        if status_code == "??":
                            untracked.append(file_path)
                    if staged_added:
                        for file in staged_added:
                            result += f"A  {file}\n"
                    if staged_modified:
                        for file in staged_modified:
                            result += f"M  {file}\n"
                    if staged_deleted:
                        for file in staged_deleted:
                            result += f"D  {file}\n"
                    if unstaged_modified:
                        for file in unstaged_modified:
                            result += f" M {file}\n"
                    if unstaged_deleted:
                        for file in unstaged_deleted:
                            result += f" D {file}\n"
                    if untracked:
                        for file in untracked:
                            result += f"?? {file}\n"
                else:
                    result += "Working tree clean\n"
            except Exception as e:
                result += f"Unable to get modified files: {str(e)}\n"
            result += "\nRecent commits:\n"
            try:
                commits = list(self.repo.repo.iter_commits(max_count=5))
                for commit in commits:
                    short_hash = commit.hexsha[:8]
                    message = commit.message.strip().split("\n")[0]
                    result += f"{short_hash} {message}\n"
            except Exception:
                result += "Unable to get recent commits\n"
            return wrap_context("gitStatus", result)
        except Exception as e:
            self.io.tool_error(f"Error generating git status: {str(e)}")
            return None

    def _todo_list_is_complete(self):
        """Return True when a todo list exists and has no unfinished tasks."""
        try:
            todo_path = self.abs_root_path(self.local_agent_folder("todo.txt"))

            if not os.path.isfile(todo_path):
                return False

            content = self.io.read_text(todo_path) or ""
        except Exception:
            return False

        task_lines = [line.strip() for line in content.splitlines() if line.strip()]
        has_tasks = any(line.startswith(("✓ ", "○ ", "→ ")) for line in task_lines)
        has_remaining = any(line.startswith(("○ ", "→ ")) for line in task_lines)

        return has_tasks and not has_remaining

    async def _reap_finished_sub_agents(self):
        """Reap finished sub-agents that have ``auto_reap`` enabled."""
        try:
            service = AgentService.get_instance(self)
            await service.reap_all_finished_agents(parent=service.get_parent(self))
        except Exception:
            logger.warning("Failed to reap finished sub-agents", exc_info=True)
