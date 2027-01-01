# AGENTS.md — Instructions for AI Coding Agents

You are working on `rss-distill`, a single-user RSS → AI-compressed HTML newsletter app built with **ports & adapters**.

**Before any change, read in this order:**
1. [docs/project.md](docs/project.md): scope, config, milestones. Find the current milestone.
2. [docs/architecture.md](docs/architecture.md): ports, adapters, pipeline rules, data model, LLM contract.
3. [CONTRIBUTING.md](CONTRIBUTING.md): hard rules, testing layers, the "add an implementation" recipe, verification gate.
4. [PLAN.md](PLAN.md): only if you need the *why* behind a decision.

**Non-negotiables (details in CONTRIBUTING.md):**
- Work one milestone at a time. Finish with the verification gate green.
- `core/` and `pipeline.py` never import adapters or SDKs. Only `container.py`, `cli.py`, and `web.py` wire concrete classes.
- Every implementation passes its port's contract tests. No network in tests.
- LLM provider and model come from config. Never hard-code model ids. v1's only LLM SDK is `google-genai`, in `adapters/llm_gemini.py`.
- Never extract or compress an already-known article. Never trust LLM output (IDs only, validated).
- Time comes from the injected `Clock`. Schema changes need a new migration.
- Out of scope: email, auth systems, JS frameworks, new dependencies without a PLAN.md decision.
- If the spec is ambiguous or contradictory, stop and ask rather than guessing. Update the doc as part of the fix.

**Updating the running container (Docker or Podman):**
- Docker Compose:
  - Rebuild and restart: `docker compose up -d --build`
  - Verify health: `docker compose ps`
  - Trigger an immediate fetch: `docker compose exec -T rss-distill rss-distill run-once`
- Podman (rootless on Windows/WSL):
  - Start the VM if stopped: `podman machine start`
  - Rebuild: `podman build --platform linux/amd64 --build-arg GIT_SHA=$(git rev-parse --short HEAD) -t rss-distill:latest -f Dockerfile .`
  - Recreate with `--userns=keep-id:uid=999,gid=999` so host mounts (`./config`, `./data`, `./logs`) match `appuser` (999) inside the container (see [.agents/skills/local-docker-deploy/SKILL.md](.agents/skills/local-docker-deploy/SKILL.md)).
  - Verify health: `podman ps` and `podman exec rss-distill supervisorctl -c /app/docker/supervisord.conf status`
  - Trigger an immediate fetch: `podman exec rss-distill rss-distill run-once`
