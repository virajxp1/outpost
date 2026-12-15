# Roadmap

## Define the first outcome

Confirm the [product brief](vision.md) with the owner. Identify one user,
one task and a measurable outcome. Open a [change issue](https://github.com/virajxp1/outpost/issues/new/choose)
for that task with a success case, a failure case and explicit non-goals.

## Choose a design for that task

Identify the data the task needs, who can access it and where it must run.
Use those constraints to choose a stack and describe the resulting boundaries
in the [architecture overview](../architecture/overview.md).

## Prepare the first implementation

Define how to run and test the task locally. Add the stack's format, lint,
type, test and build checks to `make check` as applicable. Include a
[living spec](../spec/README.md) and a regression test with the behavior.
