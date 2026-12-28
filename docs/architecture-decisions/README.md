# Architecture decision records

Records of significant architectural decisions in forge. Each ADR
captures the context, the decision, the alternatives that were
considered and rejected, and the consequences we accepted.

New ADRs follow the format of the existing files: Status, Context,
Decision, Alternatives considered, Consequences, References.
Numbering is sequential; gaps are kept for cancelled or withdrawn
proposals.

| # | Title | Status |
|---|---|---|
| [001](ADR-001-pragmatic-hexagonal.md) | Pragmatic hexagonal architecture for generated backends | Accepted |
| [002](ADR-002-ports-and-adapters.md) | Ports-and-adapters for integrations | Accepted |
| [003](ADR-003-copier-over-cookiecutter.md) | Copier over Cookiecutter as the template engine | Accepted |
| [004](ADR-004-module-level-registries.md) | Module-level registries over an explicit DI container | Accepted |
| [005](ADR-005-weld-sdks.md) | Target weld-* SDKs as the consumer surface for Python services | Accepted |
| [006](ADR-006-forge-toml-provenance-manifest.md) | `forge.toml` provenance manifest as round-trip source of truth | Accepted |
| [007](ADR-007-separate-frontend-templates.md) | Three separate frontend templates instead of one with adapters | Accepted |
| [008](ADR-008-codex-review-worktree.md) | Codex review runs in a separate git worktree | Accepted |
| [011](ADR-011-ui-kit-option-for-the-vue-template.md) | A UI kit option for the Vue template | Accepted |
| [012](ADR-012-a-list-of-frontends.md) | A list of frontends | Accepted |
| [013](ADR-013-a-dev-server-overlay-for-the-compose-frontend.md) | A dev-server overlay for the Compose frontend | Proposed |
| [014](ADR-014-a-node-http-service-without-a-database.md) | A Node HTTP service without a database | Proposed |
| [015](ADR-015-frontend-application-templates-layouts-and-menus.md) | Frontend application templates, with layouts, menus and routing from the configuration | Proposed |
| [016](ADR-016-a-live-query-extra-for-the-vue-template.md) | A live-query extra for the Vue template | Accepted |
| [017](ADR-017-a-rate-limit-key-port-for-the-gatekeeper.md) | A rate-limit key port for the gatekeeper | Proposed |
| [018](ADR-018-overload-protection-for-the-gatekeeper.md) | Overload protection for the gatekeeper | Proposed |
| [019](ADR-019-shared-state-stays-in-redis-for-the-gatekeeper.md) | Shared state stays in Redis for the gatekeeper | Proposed |
