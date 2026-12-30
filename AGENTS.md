# PVE13600 Storage Automation

## Architecture

- fnOS is the application and decision layer.
- Unraid is the physical storage and migration authority.
- Both components are independently deployed.
- Data plane and control plane must remain separate.
- Development host: macOS arm64.
- Target fnOS: Linux x86_64, Python 3.11.

## Development rules

- Follow the fnos-developer skill and official documentation.
- Include all nine lifecycle scripts in every fnOS package. Keep the official default scripts when no custom action is needed.
- Run an actual fnpack build to verify packaging. Unit tests and the Skill validator do not replace it.
- Prefer Python standard library and vanilla HTML/CSS/JS.
- Keep dependencies minimal and explicitly documented.
- Implement only the currently assigned task.
- Do not modify the upstream skill submodule.
- Never invent undocumented fnOS APIs or configuration fields.
- Clearly report assumptions and unverified behavior.
- Write tests for new business logic and failure cases.
- Do not commit changes without explicit approval.

## Safety boundaries

- Operate only inside this repository.
- Do not access production machines over SSH.
- Do not use sudo or install system-wide dependencies.
- Do not access real NAS data or production credentials.
- This repository is intended for public release. Never commit sensitive production information.
- Never execute actual storage migration during development.
- Never expose an arbitrary shell-command execution API.
- Treat migration as a recoverable, authenticated transaction.
- Use mocked services and temporary test files by default.
- Stop and ask before exceeding the assigned scope.

## Task reports

Report:
1. Files created or modified.
2. Design decisions.
3. Commands and tests actually executed.
4. Test results.
5. Remaining limitations and risks.
