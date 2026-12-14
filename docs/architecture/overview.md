# Architecture

Outpost has no application runtime, services, persistent storage or deployment
target. The repository runs [contributor checks](../engineering/repo-hygiene.md)
locally and on GitHub. Their tools do not constrain the application stack.

## Design inputs

The [first user task](../product/roadmap.md) determines the system boundary.
Before selecting infrastructure, identify the actor, the data that crosses
each trust boundary, and the outcome when an external dependency fails.

As components ship, describe their responsibilities, source paths, interfaces
and data ownership here. Explain the constraints behind the current design
and link each component to its [behavior spec](../spec/README.md).
