"""Managed bootstrap must not infer delivery policy from an installed Git binary."""
from pathlib import Path

import pytest


@pytest.mark.parametrize('script', ['bootstrap.sh', 'bootstrap_uv.sh'])
def test_managed_bootstrap_persists_archive_delivery_before_git_probe(script):
    text = (Path(__file__).parents[1] / 'tools' / script).read_text(encoding='utf-8')
    policy = '''if [[ "$ENV_TYPE" != "dev" ]]; then
  # Managed runtime consumes archives/packages; Git in PATH is not delivery policy.
  export ADAOS_GIT_MODE=disabled
  write_env_var "ADAOS_GIT_MODE" "disabled" ".env"
fi'''
    assert policy in text
    assert text.index('export ENV_TYPE="${ENV_TYPE:-prod}"') < text.index(policy)
    assert text.index(policy) < text.index('-m adaos git autodetect')
    assert text.index(policy) < text.index('log "Installing default webspace content')


@pytest.mark.parametrize("script", ["bootstrap.sh", "bootstrap_uv.sh"])
def test_shell_dev_bootstrap_requires_checkout_autostart(script):
    text = (Path(__file__).parents[1] / "tools" / script).read_text(encoding="utf-8")
    assert 'write_env_var "ADAOS_SUPERVISOR_ENABLED" "0"' not in text
    assert 'write_env_var "ADAOS_SUPERVISOR_ENABLED" "1"' in text
    assert 'AUTOSTART_SOURCE_ARG="--checkout"' in text
    assert 'autostart enable "$AUTOSTART_SOURCE_ARG"' in text
    assert 'if [[ "$INSTALL_SERVICE" == "auto" ]]; then\n    INSTALL_SERVICE="always"' in text
    assert 'd.get("supervisor_source_mode")=="checkout"' in text
    assert '.get("source")=="supervisor"' in text
    assert 'if [[ "$node_ready" != "1" && ( "$ENV_TYPE" == "dev" || "$INSTALL_SERVICE" == "always" ) ]]' in text
    assert text.index("Required Supervisor autostart installation failed") < text.index("nohup ")
    assert text.index("adaos.services.realtime_profile --implementation") < text.index(
        'write_env_var "ADAOS_REALTIME_IMPLEMENTATION"'
    )


@pytest.mark.parametrize("script", ["bootstrap.ps1", "bootstrap_uv.ps1"])
def test_windows_dev_bootstrap_requires_checkout_autostart(script):
    text = (Path(__file__).parents[1] / "tools" / script).read_text(encoding="utf-8")
    assert 'Write-EnvVar -Key "ADAOS_SUPERVISOR_ENABLED" -Value "0"' not in text
    assert 'Write-EnvVar -Key "ADAOS_SUPERVISOR_ENABLED" -Value "1"' in text
    assert '$autostartSourceArg = "--checkout"' in text
    assert 'autostart enable $autostartSourceArg' in text
    assert 'if ($InstallService -eq "auto") { $InstallService = "always" }' in text
    assert '$asObj.supervisor_source_mode -eq "checkout"' in text
    assert '$asObj.server_owner.source -eq "supervisor"' in text
    assert 'if (-not $st -and ($envType -eq "dev" -or $InstallService -eq "always"))' in text
    assert text.index("Required Supervisor autostart is not active") < text.index(
        "Start-AdaosApiDetached -BindHost"
    )
    assert text.index("adaos.services.realtime_profile @profileArgs") < text.index(
        'Write-EnvVar -Key "ADAOS_REALTIME_IMPLEMENTATION"'
    )
    assert '[string]$SidecarImplementation' in text
