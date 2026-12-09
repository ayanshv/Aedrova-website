from pathlib import Path

import pytest

from scripts.run_local_meetings import launch_configuration


def test_private_setup_required(tmp_path):
    with pytest.raises(ValueError):
        launch_configuration(tmp_path)


def test_loopback_launcher_does_not_enable_public_features(tmp_path, monkeypatch):
    root = tmp_path / "site"
    desktop = tmp_path / "desktop"
    root.mkdir()
    desktop.mkdir()
    (root / ".env.meeting-server").write_text("")
    (desktop / ".env.meetings").write_text("")
    monkeypatch.setattr("scripts.run_local_meetings.ROOT", root)
    monkeypatch.setenv("AEDROVA_SPEECH_ENABLED", "true")
    monkeypatch.setenv("AEDROVA_GATEWAY_ENABLED", "true")
    command, environment = launch_configuration(desktop)
    assert command[command.index("--host") + 1] == "127.0.0.1"
    assert environment["AEDROVA_MEETINGS_ENABLED"] == "true"
    assert environment["AEDROVA_DOTS_ENABLED"] == "true"
    for name in ("SPEECH_ENABLED", "GATEWAY_ENABLED", "CHECKOUT_ENABLED", "RELEASE_READY"):
        assert environment["AEDROVA_" + name] == "false"
    assert all(
        Path(command[i + 1]).is_file() for i, arg in enumerate(command) if arg == "--env-file"
    )


def test_openai_opt_in_keeps_release_and_checkout_closed(tmp_path, monkeypatch):
    root, desktop = tmp_path / "site", tmp_path / "desktop"
    root.mkdir()
    desktop.mkdir()
    (root / ".env.meeting-server").write_text("")
    (root / ".env.openai").write_text("")
    (desktop / ".env.meetings").write_text("")
    monkeypatch.setattr("scripts.run_local_meetings.ROOT", root)
    command, environment = launch_configuration(desktop, openai=True)
    assert str(root / ".env.openai") in command
    assert environment["AEDROVA_GATEWAY_ENABLED"] == "true"
    assert environment["AEDROVA_MODELS_FILE"] == str(root / "config/models.openai.json")
    assert environment["AEDROVA_CHECKOUT_ENABLED"] == "false"
    assert environment["AEDROVA_RELEASE_READY"] == "false"
    assert environment["AEDROVA_PRODUCTION"] == "false"


def test_optional_bud_credentials_are_loaded_without_replacing_existing_config(
    tmp_path, monkeypatch
):
    root, desktop = tmp_path / "site", tmp_path / "desktop"
    root.mkdir()
    desktop.mkdir()
    for path in [root / ".env.meeting-server", root / ".env.dots", desktop / ".env.meetings"]:
        path.write_text("")
    monkeypatch.setattr("scripts.run_local_meetings.ROOT", root)
    command, environment = launch_configuration(desktop)
    assert str(root / ".env.dots") in command
    assert str(root / ".env.meeting-server") in command
    assert environment["AEDROVA_CHECKOUT_ENABLED"] == "false"


@pytest.mark.parametrize(
    "openai,model_file", [(False, "models.anthropic.json"), (True, "models.beta.json")]
)
def test_anthropic_opt_in_keeps_public_launch_closed(tmp_path, monkeypatch, openai, model_file):
    root, desktop = tmp_path / "site", tmp_path / "desktop"
    root.mkdir()
    desktop.mkdir()
    for path in [
        root / ".env.meeting-server",
        root / ".env.openai",
        root / ".env.anthropic",
        desktop / ".env.meetings",
    ]:
        path.write_text("")
    monkeypatch.setattr("scripts.run_local_meetings.ROOT", root)
    command, environment = launch_configuration(desktop, openai=openai, anthropic=True)
    assert str(root / ".env.anthropic") in command
    assert environment["AEDROVA_MODELS_FILE"] == str(root / "config" / model_file)
    assert environment["AEDROVA_GATEWAY_ENABLED"] == "true"
    for flag in ("PRODUCTION", "CHECKOUT_ENABLED", "RELEASE_READY", "LEGAL_READY"):
        assert environment["AEDROVA_" + flag] == "false"


def test_missing_anthropic_credentials_cannot_activate(tmp_path, monkeypatch):
    root, desktop = tmp_path / "site", tmp_path / "desktop"
    root.mkdir()
    desktop.mkdir()
    (root / ".env.meeting-server").write_text("")
    (desktop / ".env.meetings").write_text("")
    monkeypatch.setattr("scripts.run_local_meetings.ROOT", root)
    with pytest.raises(ValueError, match="setup_anthropic"):
        launch_configuration(desktop, anthropic=True)


def test_stripe_bud_secret_is_loaded_beside_its_client_id(tmp_path, monkeypatch):
    """The Stripe Bud client ID sits in .env.dots and its secret in its own file; loading only
    one half fails config validation and the launch agent restarts forever."""
    root, desktop = tmp_path / "site", tmp_path / "desktop"
    root.mkdir()
    desktop.mkdir()
    for path in [
        root / ".env.meeting-server",
        root / ".env.dots",
        root / ".env.stripe-bud-staging",
        desktop / ".env.meetings",
    ]:
        path.write_text("")
    monkeypatch.setattr("scripts.run_local_meetings.ROOT", root)
    command, _ = launch_configuration(desktop)
    files = [command[i + 1] for i, arg in enumerate(command) if arg == "--env-file"]
    assert files.index(str(root / ".env.stripe-bud-staging")) > files.index(str(root / ".env.dots"))
