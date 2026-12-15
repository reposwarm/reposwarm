"""Path-safety tests for the investigation activities (core-2, core-7, core-12).

The activities run through temporalio.testing.ActivityEnvironment, so they see
a real activity context, as they would on the worker.
"""

import importlib
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

# Some older unit tests replace temporalio with a MagicMock at import time.
# These tests need the real package, so drop any mock before importing it.
for _name in [n for n in sys.modules if n == 'temporalio' or n.startswith('temporalio.')]:
    if isinstance(sys.modules[_name], MagicMock):
        del sys.modules[_name]

from temporalio.testing import ActivityEnvironment  # noqa: E402

import activities.investigate_activities as acts  # noqa: E402

if isinstance(acts.activity, MagicMock):
    acts = importlib.reload(acts)

from models import AnalyzeWithClaudeInput, ClaudeConfigOverrides, PromptContextDict  # noqa: E402
from models.workflows import ConfigOverrides  # noqa: E402

CONFIG = "investigator.core.config.Config"
CANARY = "CANARY-outside-the-clone"


async def run(fn, *args):
    return await ActivityEnvironment().run(fn, *args)


def dep_contents(result):
    """Every dependency file content the activity would send to the model."""
    out = []
    for lang in result["raw_dependencies"].values():
        for entry in lang["production_dependencies"] + lang["developer_only_dependencies"]:
            out.append((entry["full_path"], entry["content"]))
    return out


@pytest.fixture
def layout(tmp_path):
    """A clone and a secret file next to it (outside the clone)."""
    clone = tmp_path / "clone"
    clone.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text(CANARY)
    return clone, outside, secret


# --- core-2: symlinks in the analysed repo -------------------------------

class TestReadDependenciesSymlinks:

    async def test_symlink_to_file_outside_clone_is_not_read(self, layout):
        """The audit repro: requirements.txt -> secret outside the clone."""
        clone, _, secret = layout
        (clone / "requirements.txt").symlink_to(secret)

        result = await run(acts.read_dependencies_activity, str(clone))

        assert result["status"] == "success"
        assert CANARY not in result["formatted_content"]
        assert dep_contents(result) == []

    async def test_relative_symlink_outside_clone_is_not_read(self, layout):
        clone, _, _ = layout
        (clone / "package.json").symlink_to("../outside/secret.txt")

        result = await run(acts.read_dependencies_activity, str(clone))

        assert CANARY not in result["formatted_content"]

    async def test_symlink_chain_ending_outside_clone_is_not_read(self, layout):
        """A link to a link inside the clone, whose final target is outside."""
        clone, _, secret = layout
        (clone / "hop").symlink_to(secret)
        (clone / "go.mod").symlink_to("hop")

        result = await run(acts.read_dependencies_activity, str(clone))

        assert CANARY not in result["formatted_content"]

    async def test_file_under_symlinked_directory_outside_clone_is_not_read(self, layout):
        clone, outside, _ = layout
        (outside / "Cargo.toml").write_text(CANARY)
        (clone / "vendor").symlink_to(outside, target_is_directory=True)

        result = await run(acts.read_dependencies_activity, str(clone))

        assert CANARY not in result["formatted_content"]

    async def test_dev_dependency_symlink_outside_clone_is_not_read(self, layout):
        """The dev-file loop is a separate code path from the production one."""
        clone, _, secret = layout
        (clone / "requirements-dev.txt").symlink_to(secret)

        result = await run(acts.read_dependencies_activity, str(clone))

        assert CANARY not in result["formatted_content"]

    async def test_symlink_to_absolute_system_path_is_not_read(self, layout):
        clone, _, _ = layout
        (clone / "Gemfile").symlink_to("/etc/hostname")

        result = await run(acts.read_dependencies_activity, str(clone))

        assert dep_contents(result) == []

    async def test_broken_symlink_is_skipped(self, layout):
        clone, _, _ = layout
        (clone / "requirements.txt").symlink_to(clone / "does-not-exist")
        (clone / "go.mod").write_text("module example.com/x\n")

        result = await run(acts.read_dependencies_activity, str(clone))

        assert result["status"] == "success"
        assert dep_contents(result) == [("/go.mod", "module example.com/x\n")]

    async def test_symlink_to_file_inside_clone_still_works(self, layout):
        clone, _, _ = layout
        (clone / "deps").mkdir()
        (clone / "deps" / "base.txt").write_text("requests==2.0\n")
        (clone / "requirements.txt").symlink_to("deps/base.txt")

        result = await run(acts.read_dependencies_activity, str(clone))

        assert ("/requirements.txt", "requests==2.0\n") in dep_contents(result)

    async def test_symlinked_directory_inside_clone_still_works(self, layout):
        clone, _, _ = layout
        (clone / "real").mkdir()
        (clone / "real" / "go.mod").write_text("module m\n")
        (clone / "alias").symlink_to("real", target_is_directory=True)

        result = await run(acts.read_dependencies_activity, str(clone))

        assert ("/real/go.mod", "module m\n") in dep_contents(result)

    async def test_clone_path_given_through_a_symlink_still_works(self, layout, tmp_path):
        """repo_path itself may be a symlink (e.g. /var -> /private/var on macOS)."""
        clone, _, _ = layout
        (clone / "go.mod").write_text("module m\n")
        link = tmp_path / "clone-link"
        link.symlink_to(clone, target_is_directory=True)

        result = await run(acts.read_dependencies_activity, str(link))

        assert dep_contents(result) == [("/go.mod", "module m\n")]


class TestWriteAnalysisSymlinks:
    """write_analysis_result_activity writes into <clone>/arch-docs/."""

    ANALYSIS = "## Overview\n[[demo]]\nbody\n"

    async def test_arch_docs_symlink_outside_clone_is_refused(self, layout):
        clone, outside, _ = layout
        (clone / "arch-docs").symlink_to(outside, target_is_directory=True)

        with pytest.raises(Exception, match="resolves outside"):
            await run(acts.write_analysis_result_activity, str(clone.parent), str(clone), self.ANALYSIS)

        assert not (outside / "demo-arch.md").exists()

    async def test_arch_file_symlink_outside_clone_is_refused(self, layout):
        clone, outside, _ = layout
        (clone / "arch-docs").mkdir()
        target = outside / "victim.txt"
        target.write_text("untouched")
        (clone / "arch-docs" / "demo-arch.md").symlink_to(target)

        with pytest.raises(Exception, match="resolves outside"):
            await run(acts.write_analysis_result_activity, str(clone.parent), str(clone), self.ANALYSIS)

        assert target.read_text() == "untouched"

    async def test_normal_write_still_works(self, layout):
        clone, _, _ = layout

        result = await run(acts.write_analysis_result_activity, str(clone.parent), str(clone), self.ANALYSIS)

        assert result["arch_file_path"] == os.path.join(str(clone), "arch-docs", "demo-arch.md")
        assert "body" in (clone / "arch-docs" / "demo-arch.md").read_text()


# --- core-7: repo_name path traversal on hub write -------------------------

BAD_NAMES = [
    "../escaped",
    "../../escaped",
    "/abs/escaped",
    "sub/name",
    "name/",
    "..\\escaped",
    ".",
    "..",
    "   ",
    "nul\x00byte",
    "a" * 300,
]

# Odd-looking but single path components: they must stay inside the hub dir.
ODD_BUT_SAFE = [
    "..%2fescaped",
    "%2e%2e%2fescaped",
    "․․escaped",  # one-dot leaders, not ASCII dots
    "．．escaped",  # fullwidth full stops
    "...",
    ".github",
]


class TestArchHubRepoName:

    @pytest.fixture
    def hub(self, tmp_path):
        hub = tmp_path / "hub"
        with patch(f"{CONFIG}.ARCH_HUB_MODE", "local"), \
             patch(f"{CONFIG}.ARCH_HUB_LOCAL_PATH", str(hub)), \
             patch(f"{CONFIG}.ARCH_HUB_FILES_DIR", ""):
            yield hub

    @staticmethod
    def all_files(root):
        return sorted(str(p) for p in root.rglob("*"))

    async def test_dotdot_repo_name_writes_nothing_outside_hub(self, hub, tmp_path):
        """The audit repro: repo_name='../escaped'."""
        with pytest.raises(Exception, match="unsafe repo_name"):
            await run(acts.save_to_arch_hub, [{"repo_name": "../escaped", "arch_file_content": "x"}])

        assert not (tmp_path / "escaped.arch.md").exists()

    @pytest.mark.parametrize("name", BAD_NAMES)
    async def test_bad_repo_name_is_an_error_and_nothing_is_written(self, hub, tmp_path, name):
        before = self.all_files(tmp_path)

        with pytest.raises(Exception, match="unsafe repo_name"):
            await run(acts.save_to_arch_hub, [{"repo_name": name, "arch_file_content": "x"}])

        after = [p for p in self.all_files(tmp_path) if p.endswith(".arch.md")]
        assert after == [p for p in before if p.endswith(".arch.md")]

    async def test_one_bad_name_in_a_batch_writes_none_of_the_batch(self, hub):
        files = [
            {"repo_name": "good", "arch_file_content": "x"},
            {"repo_name": "../escaped", "arch_file_content": "x"},
        ]

        with pytest.raises(Exception, match="unsafe repo_name"):
            await run(acts.save_to_arch_hub, files)

        assert not (hub / "good.arch.md").exists()

    @pytest.mark.parametrize("name", ODD_BUT_SAFE)
    async def test_odd_names_stay_inside_hub(self, hub, tmp_path, name):
        result = await run(acts.save_to_arch_hub, [{"repo_name": name, "arch_file_content": "x"}])

        assert result["status"] == "success"
        written = [p for p in tmp_path.rglob("*.arch.md")]
        assert written == [hub / f"{name}.arch.md"]

    async def test_existing_symlink_in_hub_is_not_followed(self, hub, tmp_path):
        hub.mkdir()
        victim = tmp_path / "victim.txt"
        victim.write_text("untouched")
        (hub / "demo.arch.md").symlink_to(victim)

        with pytest.raises(Exception, match="resolves outside"):
            await run(acts.save_to_arch_hub, [{"repo_name": "demo", "arch_file_content": "x"}])

        assert victim.read_text() == "untouched"

    async def test_git_mode_rejects_bad_name_before_cloning(self, tmp_path):
        with patch(f"{CONFIG}.ARCH_HUB_MODE", "git"), \
             patch(f"{CONFIG}.ARCH_HUB_BASE_URL", "https://github.com/example"), \
             patch("investigator.core.git_manager.GitRepositoryManager") as gm:
            with pytest.raises(Exception, match="unsafe repo_name"):
                await run(acts.save_to_arch_hub, [{"repo_name": "../escaped", "arch_file_content": "x"}])

        gm.assert_not_called()


# --- core-12: force_section reaches the analysis activity ------------------

class TestForceSection:

    def test_workflow_overrides_keep_force_section(self):
        """The workflow builds ClaudeConfigOverrides from ConfigOverrides.model_dump()."""
        wf = ConfigOverrides(force_section="hl_overview", claude_model="m")

        overrides = ClaudeConfigOverrides(**wf.model_dump())

        assert overrides.force_section == "hl_overview"

    @pytest.fixture
    def fakes(self, monkeypatch):
        monkeypatch.setenv("PROMPT_CONTEXT_STORAGE", "file")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
        monkeypatch.delenv("CLAUDE_PROVIDER", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_USE_BEDROCK", raising=False)

        cache = MagicMock()
        cache.check_prompt_needs_analysis.return_value = {
            "needs_analysis": False,
            "cached_result": "CACHED",
            "cached_result_key": "k-cached",
            "reason": "cache hit",
        }
        cache.save_prompt_result.return_value = {"status": "success", "cache_key": "k-fresh"}

        context = MagicMock()
        context.get_prompt_and_context.return_value = {
            "prompt_content": "p", "repo_structure": "s", "context": "",
        }
        context.to_dict.return_value = {"repo_name": "demo", "step_name": "hl_overview"}

        analyzer = MagicMock()
        analyzer.analyze_with_context.return_value = "FRESH"

        with patch("activities.investigation_cache.InvestigationCache", return_value=cache), \
             patch("utils.prompt_context.create_prompt_context_manager"), \
             patch("utils.prompt_context.create_prompt_context_from_dict", return_value=context), \
             patch("investigator.core.claude_analyzer.ClaudeAnalyzer", return_value=analyzer):
            yield cache, analyzer

    @staticmethod
    def make_input(force_section):
        return AnalyzeWithClaudeInput(
            context_dict=PromptContextDict(repo_name="demo", step_name="hl_overview"),
            config_overrides=ClaudeConfigOverrides(force_section=force_section),
            latest_commit="abcdef1234567",
        )

    async def test_force_section_for_this_step_bypasses_cache(self, fakes):
        cache, analyzer = fakes

        out = await run(acts.analyze_with_claude_context, self.make_input("hl_overview"))

        assert out.cached is False
        cache.check_prompt_needs_analysis.assert_not_called()
        analyzer.analyze_with_context.assert_called_once()

    async def test_force_all_bypasses_cache(self, fakes):
        cache, _ = fakes

        out = await run(acts.analyze_with_claude_context, self.make_input("__all__"))

        assert out.cached is False
        cache.check_prompt_needs_analysis.assert_not_called()

    async def test_force_for_another_step_keeps_cache(self, fakes):
        cache, analyzer = fakes

        out = await run(acts.analyze_with_claude_context, self.make_input("other_step"))

        assert out.cached is True
        analyzer.analyze_with_context.assert_not_called()
