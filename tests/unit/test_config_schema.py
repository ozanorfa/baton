from importlib.resources import files

import pytest
import yaml
from pydantic import ValidationError

from ai_orchestrator.config.schema import AppConfig, warn_unknown_keys


def load_defaults() -> dict:
    text = (files("ai_orchestrator.config") / "defaults.yaml").read_text(encoding="utf-8")
    return yaml.safe_load(text)


def test_defaults_yaml_is_valid() -> None:
    config = AppConfig.model_validate(load_defaults())
    assert config.pipeline.stages == [
        "planner", "designer", "baseline", "coder", "tester", "reviewer", "publisher"
    ]
    assert set(config.pipeline.presets) == {"quick", "tdd"}  # ADR-040
    assert config.roles["test_writer"].enabled is False  # only the tdd preset turns it on
    assert config.roles["coder"].provider == "claude"
    assert config.roles["designer"].enabled is False
    assert config.roles["publisher"].enabled is False  # opt-in (ADR-014)
    assert config.providers["claude"].timeout_s == 900
    assert warn_unknown_keys(config, "defaults.yaml") == []


def test_bad_value_fails_with_key_in_message() -> None:
    data = load_defaults()
    data["providers"]["claude"]["timeout_s"] = -5
    with pytest.raises(ValidationError, match="timeout_s"):
        AppConfig.model_validate(data)


def test_stage_without_role_fails() -> None:
    data = load_defaults()
    data["pipeline"]["stages"].append("auditor")
    with pytest.raises(ValidationError, match="'auditor' has no entry under 'roles'"):
        AppConfig.model_validate(data)


def test_role_with_unknown_provider_fails() -> None:
    data = load_defaults()
    data["roles"]["coder"]["provider"] = "mystery"
    with pytest.raises(ValidationError, match="unknown provider 'mystery'"):
        AppConfig.model_validate(data)


def test_unknown_keys_warn() -> None:
    data = load_defaults()
    data["pipeline"]["paralellism"] = 4  # typo'd key at a nested level
    data["telemetry"] = True  # unknown top-level key
    config = AppConfig.model_validate(data)
    with pytest.warns(UserWarning, match="unknown config keys in test.yaml") as record:
        found = warn_unknown_keys(config, "test.yaml")
    assert sorted(found) == ["pipeline.paralellism", "telemetry"]
    assert len(record) == 1


# -- 0.3: fallbacks, presets, pause (ADR-039/040/043) --------------------------------


def test_unknown_fallback_provider_fails() -> None:
    data = load_defaults()
    data["roles"]["coder"]["fallback"] = ["codex", "ghost"]
    with pytest.raises(ValidationError, match="unknown fallback provider 'ghost'"):
        AppConfig.model_validate(data)


def test_preset_naming_an_unknown_stage_fails() -> None:
    data = load_defaults()
    data["pipeline"]["presets"]["mine"] = {"stages": ["planner", "auditor"]}
    with pytest.raises(ValidationError, match="preset 'mine' names stage 'auditor'"):
        AppConfig.model_validate(data)


def test_preset_enabling_a_stage_it_does_not_run_fails() -> None:
    data = load_defaults()
    data["pipeline"]["presets"]["mine"] = {"stages": ["coder"], "enable": ["tester"]}
    with pytest.raises(ValidationError, match="enables 'tester', which is not one of its stages"):
        AppConfig.model_validate(data)


def test_pause_after_must_name_a_role() -> None:
    data = load_defaults()
    data["pipeline"]["pause_after"] = "lunch"
    with pytest.raises(ValidationError, match="pause_after names 'lunch'"):
        AppConfig.model_validate(data)


def test_guard_rounds_are_bounded() -> None:
    data = load_defaults()
    data["guard"] = {"max_rounds": 50}
    with pytest.raises(ValidationError, match="max_rounds"):
        AppConfig.model_validate(data)
