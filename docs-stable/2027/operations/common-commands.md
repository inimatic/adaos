# Common Commands

Status: public current-state command guide.

## Everyday Commands

```bash
adaos --help
adaos where
adaos install
adaos update
adaos skill list
adaos scenario list
adaos node status
adaos node reliability
adaos autostart status
```

## One-Line Bootstrap Variants

Linux:

```bash
curl -fsSL https://raw.githubusercontent.com/inimatic/adaos/main/tools/init/linux/init.sh | bash -s -- --zone ru
```

Windows PowerShell:

```powershell
& ([scriptblock]::Create((iwr -UseBasicParsing https://raw.githubusercontent.com/inimatic/adaos/main/tools/init/windows/init.ps1).Content)) -ZoneId ru
```

Useful options:

```bash
--join-code CODE
--node-name "Kitchen Member"
--role hub
--install-service auto
--no-core-update
--use-git-from https://github.com/<you>/adaos.git --rev my-branch
```

Windows uses corresponding PowerShell names such as `-JoinCode`, `-NodeName`,
`-Role`, `-InstallService`, and `-NoCoreUpdate`.

Windows autostart writes its node-specific launcher under `runtime/autostart/`
in the node home. Existing scheduled tasks can continue using their registered
launchers. Enabling autostart again registers the current path.

## Node Logs and Diagnostics

`ADAOS_BASE_DIR` selects the node home. Core logs are under `logs/core/`.
Verified Application execution writes skill logs under
`logs/applications/<application-id>/<release-version>/<skill>/`.
Standalone installed skills use `logs/skills/<skill>/<version>/`.
These paths sit outside the A/B slots and use the full version.

`adaos dev root logs --save` and `adaos dev root log-tail --save` save exports
under `logs/snapshots/root/` by default. Use `--save-dir` for an explicit
destination. API bind preflight reports are written under `diagnostics/`.

