"""
Tests for cecli/helpers/skills.py
"""

import os
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from cecli.helpers.skills import SkillsManager, _normalize_allowed_tools


class TestSkills:
    """Test suite for skills helper module."""

    @pytest.fixture(autouse=True)
    def setup(self):
        """Set up test fixtures."""
        import shutil

        self.temp_dir = tempfile.mkdtemp()

        yield

        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

    def test_skills_manager_initialization(self):
        """Test that SkillsManager initializes correctly."""
        # Test with empty directory paths
        manager = SkillsManager([])

        assert manager.directory_paths == [
            Path.home() / ".cecli" / "skills",
            Path.home() / ".agents" / "skills",
        ]
        assert manager.include_list is None
        assert manager.exclude_list == set()
        assert manager.root is None
        # Test _loaded_skills is initialized as empty set
        assert manager._loaded_skills == set()

        # Test with directory paths
        manager = SkillsManager(["/tmp/test"])
        # "/tmp/test" + two default home dirs = 3 paths
        assert len(manager.directory_paths) == 3
        assert isinstance(manager.directory_paths[0], Path)
        assert manager._loaded_skills == set()

        # Test with include/exclude lists
        manager = SkillsManager(
            ["/tmp/test"],
            include_list=["skill1", "skill2"],
            exclude_list=["skill3"],
            root="/tmp",
        )
        # "/tmp/test" + two local defaults + two home defaults = 5 paths
        assert len(manager.directory_paths) == 5
        assert Path("/tmp/test").resolve() in manager.directory_paths
        assert (Path("/tmp") / ".cecli" / "skills").resolve() in manager.directory_paths
        assert (Path("/tmp") / ".agents" / "skills").resolve() in manager.directory_paths
        assert manager.include_list == {"skill1", "skill2"}
        assert manager.exclude_list == {"skill3"}
        assert manager.root == Path("/tmp").expanduser().resolve()
        assert manager._loaded_skills == set()

    def test_local_default_skills_dir(self):
        """Local default {root}/.cecli/skills and {root}/.agents/skills are included."""
        manager = SkillsManager([], root="/tmp/local-root")

        paths = [str(p) for p in manager.directory_paths]
        assert (Path("/tmp/local-root") / ".cecli" / "skills").resolve() in manager.directory_paths
        assert (Path("/tmp/local-root") / ".agents" / "skills").resolve() in manager.directory_paths
        assert str(Path.home() / ".cecli" / "skills") in paths
        assert str(Path.home() / ".agents" / "skills") in paths

    def test_cecli_dirs_precede_agents_dirs(self):
        """cecli's own dirs are scanned before .agents dirs within a locality."""
        manager = SkillsManager([], root="/tmp/local-root")
        paths = manager.directory_paths

        local_cecli = (Path("/tmp/local-root") / ".cecli" / "skills").resolve()
        local_agents = (Path("/tmp/local-root") / ".agents" / "skills").resolve()
        global_cecli = Path.home() / ".cecli" / "skills"
        global_agents = Path.home() / ".agents" / "skills"

        assert paths.index(local_cecli) < paths.index(local_agents)
        assert paths.index(global_cecli) < paths.index(global_agents)

    def test_local_dirs_precede_global_regardless_of_standard(self):
        """Locality dominates: local .agents beats global .cecli."""
        manager = SkillsManager([], root="/tmp/local-root")
        paths = manager.directory_paths

        local_agents = (Path("/tmp/local-root") / ".agents" / "skills").resolve()
        global_cecli = Path.home() / ".cecli" / "skills"
        global_agents = Path.home() / ".agents" / "skills"

        assert paths.index(local_agents) < paths.index(global_cecli)
        assert paths.index(local_agents) < paths.index(global_agents)

    def test_configured_agents_dir_does_not_outrank_cecli(self):
        """A configured .agents dir is still iterated after .cecli dirs."""
        config_agents = str(Path("/tmp/local-root") / ".agents" / "skills")
        manager = SkillsManager([config_agents], root="/tmp/local-root")

        local_cecli = (Path("/tmp/local-root") / ".cecli" / "skills").resolve()
        configured_agents = Path(config_agents).resolve()

        assert manager.directory_paths.index(local_cecli) < manager.directory_paths.index(
            configured_agents
        )

    def test_cecli_skill_definition_wins_over_agents_same_name(self, monkeypatch):
        """A cecli same-name skill definition wins over the .agents one."""
        import shutil

        def write_skill(base_dir, name, description):
            skill_dir = base_dir / name
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n",
                encoding="utf-8",
            )

        # Local: {root}/.cecli/skills wins over {root}/.agents/skills
        root = Path(self.temp_dir)
        write_skill(root / ".cecli" / "skills", "dup-skill", "cecli-local")
        write_skill(root / ".agents" / "skills", "dup-skill", "agents-local")

        manager = SkillsManager([], root=str(root))
        found = {skill.name: skill for skill in manager.find_skills()}["dup-skill"]
        assert found.description == "cecli-local"
        assert found.path == (root / ".cecli" / "skills" / "dup-skill").resolve()

        # Global: ~/.cecli/skills wins over ~/.agents/skills
        fake_home = Path(tempfile.mkdtemp())
        try:
            monkeypatch.setattr(Path, "home", lambda: fake_home)
            write_skill(fake_home / ".cecli" / "skills", "dup-skill", "cecli-global")
            write_skill(fake_home / ".agents" / "skills", "dup-skill", "agents-global")

            manager = SkillsManager([])
            found = {skill.name: skill for skill in manager.find_skills()}["dup-skill"]
            assert found.description == "cecli-global"
            assert found.path == (fake_home / ".cecli" / "skills" / "dup-skill").resolve()
        finally:
            shutil.rmtree(fake_home)

    def test_create_and_parse_skill(self):
        """Test creating a skill and parsing its metadata."""
        # Create a skill directory structure
        skill_dir = Path(self.temp_dir) / "test-skill"
        skill_dir.mkdir()

        # Create SKILL.md with proper format
        skill_md = skill_dir / "SKILL.md"
        skill_md.write_text("""---
name: test-skill
description: A test skill
---

# Test Skill

These are the main instructions.
""")

        # Create references directory
        ref_dir = skill_dir / "references"
        ref_dir.mkdir()
        (ref_dir / "api.md").write_text("# API Documentation")

        # Create scripts directory
        scripts_dir = skill_dir / "scripts"
        scripts_dir.mkdir()
        (scripts_dir / "setup.sh").write_text("#!/bin/bash\necho 'Setup script'")

        # Create assets directory
        assets_dir = skill_dir / "assets"
        assets_dir.mkdir()
        (assets_dir / "icon.png").write_bytes(b"fake_png_data")

        # Test loading the complete skill
        manager = SkillsManager([self.temp_dir])
        skill_content = manager.get_skill_content("test-skill")

        assert skill_content is not None
        assert skill_content.metadata.name == "test-skill"
        assert skill_content.metadata.description == "A test skill"
        assert skill_content.instructions == "# Test Skill\n\nThese are the main instructions."

        # Check references - should be Path objects
        assert len(skill_content.references) == 1
        assert "api.md" in skill_content.references
        assert isinstance(skill_content.references["api.md"], Path)
        assert skill_content.references["api.md"].name == "api.md"

        # Check scripts - should be Path objects
        assert len(skill_content.scripts) == 1
        assert "setup.sh" in skill_content.scripts
        assert isinstance(skill_content.scripts["setup.sh"], Path)
        assert skill_content.scripts["setup.sh"].name == "setup.sh"

        # Check assets - should be Path objects
        assert len(skill_content.assets) == 1
        assert "icon.png" in skill_content.assets
        assert isinstance(skill_content.assets["icon.png"], Path)
        assert skill_content.assets["icon.png"].name == "icon.png"

        # Test that skill was NOT added to _loaded_skills (only load_skill() does that)
        assert "test-skill" not in manager._loaded_skills
        assert manager._loaded_skills == set()

    def test_allowed_tools_scalar_is_split(self):
        """A comma-separated allowed-tools scalar is normalized into a list."""
        skill_dir = Path(self.temp_dir) / "scalar-tools"
        skill_dir.mkdir()

        (skill_dir / "SKILL.md").write_text("""---
name: scalar-tools
description: Skill with a scalar allowed-tools value
allowed-tools: Bash(git commit -m "a, b"), Read, Bash(spark-ssh.sh:*)
---

# Scalar Tools
""")

        manager = SkillsManager([self.temp_dir])
        metadata = manager._parse_skill_metadata(skill_dir / "SKILL.md")

        assert metadata.allowed_tools == [
            'Bash(git commit -m "a, b")',
            "Read",
            "Bash(spark-ssh.sh:*)",
        ]

        summary = manager.get_skill_summary("scalar-tools")
        assert 'Allowed tools: Bash(git commit -m "a, b"), Read, Bash(spark-ssh.sh:*)' in summary

    def test_allowed_tools_list_is_preserved(self):
        """A YAML sequence for allowed-tools is preserved as a list."""
        skill_dir = Path(self.temp_dir) / "list-tools"
        skill_dir.mkdir()

        (skill_dir / "SKILL.md").write_text("""---
name: list-tools
description: Skill with a list allowed-tools value
allowed-tools:
  - Read
  - Bash(ls:*)
---

# List Tools
""")

        manager = SkillsManager([self.temp_dir])
        metadata = manager._parse_skill_metadata(skill_dir / "SKILL.md")

        assert metadata.allowed_tools == ["Read", "Bash(ls:*)"]

    def test_allowed_tools_normalization_validates_types(self):
        """Unsupported allowed-tools values raise and missing values become empty."""
        assert _normalize_allowed_tools(None) == []
        assert _normalize_allowed_tools("  ") == []
        assert _normalize_allowed_tools(["Read", "  "]) == ["Read"]

        with pytest.raises(ValueError):
            _normalize_allowed_tools(42)

        with pytest.raises(ValueError):
            _normalize_allowed_tools(["Read", 42])

    def test_skill_with_invalid_allowed_tools_is_skipped(self):
        """A skill whose allowed-tools has an invalid type is not loaded."""
        skill_dir = Path(self.temp_dir) / "bad-tools"
        skill_dir.mkdir()

        (skill_dir / "SKILL.md").write_text("""---
name: bad-tools
description: Skill with invalid allowed-tools
allowed-tools: 42
---

# Bad Tools
""")

        manager = SkillsManager([self.temp_dir])

        assert "bad-tools" not in [skill.name for skill in manager.find_skills(reload=True)]

    def test_skill_summary_loader(self, monkeypatch):
        """Test the skill_summary_loader function."""
        # Isolate from the real ~/.cecli/skills directory so the test is
        # deterministic regardless of what's configured on the device.
        monkeypatch.setattr(Path, "home", lambda: Path(self.temp_dir))
        # Create a skill directory structure
        skill_dir = Path(self.temp_dir) / "test-skill"
        skill_dir.mkdir()

        # Create SKILL.md
        skill_md = skill_dir / "SKILL.md"
        skill_md.write_text("""---
name: test-skill
description: A test skill for validation
---

# Test Skill

Test content.
""")
        # Test the skill summary loader (class method)
        summary = SkillsManager.skill_summary_loader([self.temp_dir])

        # Check that the temp-dir skill is visible in the summary
        assert "Skill: test-skill" in summary
        assert "Description: A test skill for validation" in summary

        # Test with include list
        summary = SkillsManager.skill_summary_loader([self.temp_dir], include_list=["test-skill"])
        assert "Skill: test-skill" in summary

        # Test with exclude list - the temp-dir skill should be excluded
        summary = SkillsManager.skill_summary_loader([self.temp_dir], exclude_list=["test-skill"])
        assert "Skill: test-skill" not in summary

    def test_resolve_skill_directories(self):
        """Test the resolve_skill_directories function."""
        # Test with absolute path
        paths = SkillsManager.resolve_skill_directories([self.temp_dir])
        assert len(paths) == 1
        assert paths[0] == Path(self.temp_dir).resolve()

        # Test with relative path and root
        paths = SkillsManager.resolve_skill_directories(["./test-dir"], root=self.temp_dir)
        # Should not resolve because directory doesn't exist
        assert len(paths) == 0

        # Create the directory and test again
        test_dir = Path(self.temp_dir) / "test-dir"
        test_dir.mkdir()
        paths = SkillsManager.resolve_skill_directories(["./test-dir"], root=self.temp_dir)
        assert len(paths) == 1
        assert paths[0] == test_dir.resolve()

        # Test with non-existent path
        paths = SkillsManager.resolve_skill_directories(["/non-existent/path"])
        assert len(paths) == 0

    def test_remove_skill(self):
        """Test the remove_skill instance method."""
        # Create a skill directory structure
        skill_dir = Path(self.temp_dir) / "test-skill"
        skill_dir.mkdir()

        # Create SKILL.md
        skill_md = skill_dir / "SKILL.md"
        skill_md.write_text("""---
name: test-skill
description: A test skill
---

# Test Skill

Test content.
""")

        # Create a mock coder with agent mode
        mock_coder = MagicMock()
        mock_coder.edit_format = "agent"
        mock_coder.skills_includelist = []
        mock_coder.skills_excludelist = []

        # Create skills manager with coder reference
        manager = SkillsManager([self.temp_dir], coder=mock_coder)

        # First add the skill
        result = manager.load_skill("test-skill")
        assert "Skill 'test-skill' loaded successfully" in result
        assert "test-skill" in manager._loaded_skills

        # Test removing a skill that exists
        result = manager.remove_skill("test-skill")
        assert result == "Skill 'test-skill' removed successfully."
        assert "test-skill" not in manager._loaded_skills

        # Test removing the same skill again (should say not loaded)
        result = manager.remove_skill("test-skill")
        assert result == "Skill 'test-skill' is not loaded."

        # Test removing a skill not in include list (but not loaded)
        mock_coder2 = MagicMock()
        mock_coder2.edit_format = "agent"
        mock_coder2.skills_includelist = []
        mock_coder2.skills_excludelist = []

        manager2 = SkillsManager([self.temp_dir], coder=mock_coder2)
        result = manager2.remove_skill("test-skill")
        assert result == "Skill 'test-skill' is not loaded."

        # Test without coder reference
        manager_no_coder = SkillsManager([self.temp_dir])
        result = manager_no_coder.remove_skill("test-skill")
        assert result == "Error: Skills manager not connected to a coder instance."

        # Test non-agent mode (diff-fenced, whole, udiff, etc.)
        mock_coder3 = MagicMock()
        mock_coder3.edit_format = "diff-fenced"
        mock_coder3.skills_includelist = ["test-skill"]
        mock_coder3.skills_excludelist = []

        manager3 = SkillsManager([self.temp_dir], coder=mock_coder3)
        assert "Skill 'test-skill' loaded successfully" in manager3.load_skill("test-skill")
        assert "test-skill" in manager3._loaded_skills
        result = manager3.remove_skill("test-skill")
        assert result == "Skill 'test-skill' removed successfully."
        assert "test-skill" not in manager3._loaded_skills

        # Test with empty skill name
        mock_coder4 = MagicMock()
        mock_coder4.edit_format = "agent"
        mock_coder4.skills_includelist = []
        mock_coder4.skills_excludelist = []

        manager4 = SkillsManager([self.temp_dir], coder=mock_coder4)
        result = manager4.remove_skill("")
        assert result == "Error: Skill name is required."

    def test_load_skill(self):
        """Test the add_skill instance method."""
        # Create a skill directory structure
        skill_dir = Path(self.temp_dir) / "test-skill"
        skill_dir.mkdir()

        # Create SKILL.md
        skill_md = skill_dir / "SKILL.md"
        skill_md.write_text("""---
name: test-skill
description: A test skill
---

# Test Skill

Test content.
""")

        # Create a mock coder with agent mode
        mock_coder = MagicMock()
        mock_coder.edit_format = "agent"
        mock_coder.skills_includelist = []
        mock_coder.skills_excludelist = []

        # Create skills manager with coder reference
        manager = SkillsManager([self.temp_dir], coder=mock_coder)

        # Test adding a skill that exists
        result = manager.load_skill("test-skill")
        assert "Skill 'test-skill' loaded successfully" in result
        assert "test-skill" in manager._loaded_skills

        # Test adding the same skill again (should say already loaded)
        result = manager.load_skill("test-skill")
        assert "Skill 'test-skill' is already loaded" in result

        # Test adding a non-existent skill
        result = manager.load_skill("non-existent-skill")
        assert "Error: Skill 'non-existent-skill' not found in configured directories." in result
        assert "non-existent-skill" not in manager._loaded_skills

        # Test with skill in exclude list (should still work since add_skill doesn't check exclude list)
        mock_coder2 = MagicMock()
        mock_coder2.edit_format = "agent"
        mock_coder2.skills_includelist = []
        mock_coder2.skills_excludelist = ["test-skill"]

        manager2 = SkillsManager([self.temp_dir], coder=mock_coder2)
        result = manager2.load_skill("test-skill")
        assert "Skill 'test-skill' loaded successfully" in result
        assert "test-skill" in manager2._loaded_skills

        # Test without coder reference
        manager_no_coder = SkillsManager([self.temp_dir])
        result = manager_no_coder.load_skill("test-skill")
        assert result == "Error: Skills manager not connected to a coder instance."

        # Test non-agent mode (diff-fenced, whole, udiff, etc.)
        mock_coder3 = MagicMock()
        mock_coder3.edit_format = "diff-fenced"
        mock_coder3.skills_includelist = []
        mock_coder3.skills_excludelist = []

        manager3 = SkillsManager([self.temp_dir], coder=mock_coder3)
        result = manager3.load_skill("test-skill")
        assert "Skill 'test-skill' loaded successfully" in result
        assert "test-skill" in manager3._loaded_skills

    def test_get_skill_content_does_not_add_to_loaded_skills(self):
        """Test that get_skill_content() does NOT add to _loaded_skills."""
        # Create two skill directory structures
        skill_dir1 = Path(self.temp_dir) / "skill1"
        skill_dir1.mkdir()
        skill_md1 = skill_dir1 / "SKILL.md"
        skill_md1.write_text("""---
name: skill1
description: First test skill
---

# Skill 1

Test content.
""")

        skill_dir2 = Path(self.temp_dir) / "skill2"
        skill_dir2.mkdir()
        skill_md2 = skill_dir2 / "SKILL.md"
        skill_md2.write_text("""---
name: skill2
description: Second test skill
---

# Skill 2

Test content.
""")

        # Create skills manager
        manager = SkillsManager([self.temp_dir])

        # Test initial state
        assert manager._loaded_skills == set()

        # Get first skill content
        skill1 = manager.get_skill_content("skill1")
        assert skill1 is not None
        assert manager._loaded_skills == set()  # Should NOT be added

        # Get second skill content
        skill2 = manager.get_skill_content("skill2")
        assert skill2 is not None
        assert manager._loaded_skills == set()  # Should NOT be added

        # Get non-existent skill (should not add to _loaded_skills)
        skill3 = manager.get_skill_content("nonexistent")
        assert skill3 is None
        assert manager._loaded_skills == set()

        # Get same skill again (should not add to _loaded_skills)
        skill1_again = manager.get_skill_content("skill1")
        assert skill1_again is not None
        assert manager._loaded_skills == set()

    def test_get_skills_content_only_returns_loaded_skills(self):
        """Test that get_skills_content() only returns skills in _loaded_skills."""
        # Create two skill directory structures
        skill_dir1 = Path(self.temp_dir) / "skill1"
        skill_dir1.mkdir()
        skill_md1 = skill_dir1 / "SKILL.md"
        skill_md1.write_text("""---
name: skill1
description: First test skill
---

# Skill 1

Test content.
""")

        skill_dir2 = Path(self.temp_dir) / "skill2"
        skill_dir2.mkdir()
        skill_md2 = skill_dir2 / "SKILL.md"
        skill_md2.write_text("""---
name: skill2
description: Second test skill
---

# Skill 2

Test content.
""")

        # Create skills manager
        manager = SkillsManager([self.temp_dir])

        # Test with no loaded skills
        content = manager.get_skills_content()
        assert content is None

        # Load only skill1 via load_skill() (requires mock coder)
        mock_coder = MagicMock()
        mock_coder.edit_format = "agent"
        mock_coder.skills_includelist = []
        mock_coder.skills_excludelist = []
        manager.coder = mock_coder

        result = manager.load_skill("skill1")
        assert "Skill 'skill1' loaded successfully" in result
        content = manager.get_skills_content()
        assert content is not None
        assert "skill1" in content
        assert "skill2" not in content

        # Load skill2 as well
        result = manager.load_skill("skill2")
        assert "Skill 'skill2' loaded successfully" in result
        content = manager.get_skills_content()
        assert content is not None
        assert "skill1" in content
        assert "skill2" in content

    def test_add_skill_updates_loaded_skills(self):
        """Test that load_skill() updates _loaded_skills."""
        # Create a skill directory structure
        skill_dir = Path(self.temp_dir) / "test-skill"
        skill_dir.mkdir()
        skill_md = skill_dir / "SKILL.md"
        skill_md.write_text("""---
name: test-skill
description: A test skill
---

# Test Skill

Test content.
""")

        # Create a mock coder with agent mode
        mock_coder = MagicMock()
        mock_coder.edit_format = "agent"
        mock_coder.skills_includelist = []
        mock_coder.skills_excludelist = []

        # Create skills manager
        manager = SkillsManager([self.temp_dir], coder=mock_coder)

        # Test initial state
        assert manager._loaded_skills == set()

        # Add skill via load_skill() (simulating /load-skill command)
        result = manager.load_skill("test-skill")
        assert "Skill 'test-skill' loaded successfully" in result
        assert "test-skill" in manager._loaded_skills

        # Test get_skills_content returns the skill
        content = manager.get_skills_content()
        assert content is not None
        assert "test-skill" in content

    def test_remove_skill_updates_loaded_skills(self):
        """Test that remove_skill() updates _loaded_skills."""
        # Create a skill directory structure
        skill_dir = Path(self.temp_dir) / "test-skill"
        skill_dir.mkdir()
        skill_md = skill_dir / "SKILL.md"
        skill_md.write_text("""---
name: test-skill
description: A test skill
---

# Test Skill

Test content.
""")

        # Create a mock coder with agent mode
        mock_coder = MagicMock()
        mock_coder.edit_format = "agent"
        mock_coder.skills_includelist = []
        mock_coder.skills_excludelist = []

        # Create skills manager and load the skill first via load_skill()
        manager = SkillsManager([self.temp_dir], coder=mock_coder)
        result = manager.load_skill("test-skill")
        assert "Skill 'test-skill' loaded successfully" in result
        assert "test-skill" in manager._loaded_skills

        # Remove the skill
        result = manager.remove_skill("test-skill")
        assert result == "Skill 'test-skill' removed successfully."
        assert "test-skill" not in manager._loaded_skills

        # Test get_skills_content returns None
        content = manager.get_skills_content()
        assert content is None

    def test_skill_not_loaded_when_get_skill_content_fails(self):
        """Test that skill is not added to _loaded_skills when get_skill_content() fails."""
        # Create a skill directory structure with invalid SKILL.md (no frontmatter)
        skill_dir = Path(self.temp_dir) / "invalid-skill"
        skill_dir.mkdir()
        skill_md = skill_dir / "SKILL.md"
        skill_md.write_text("""# Invalid Skill

No frontmatter, so get_skill_content() should fail.
""")

        # Create skills manager
        manager = SkillsManager([self.temp_dir])

        # Try to get invalid skill content
        skill = manager.get_skill_content("invalid-skill")
        assert skill is None
        assert manager._loaded_skills == set()

        # Test get_skills_content returns None
        content = manager.get_skills_content()
        assert content is None
