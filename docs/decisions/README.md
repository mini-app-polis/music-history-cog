# Architecture Decision Records

This directory contains Architecture Decision Records (ADRs) for this
repository. ADRs document significant architectural decisions, the
context around them, and their consequences.

## Format

Each ADR is a markdown file named `ADR-NNNN-short-slug.md` where `NNNN`
is a zero-padded four-digit sequence number starting at `0001`. This
matches the ecosystem-standards DOC-005 specification. An ADR in another
repository is cited with that repository's name first, as in
`ecosystem-standards ADR-0009`.

Each ADR uses three sections: **Context** (what forces motivated the
decision), **Decision** (what change is being made), and
**Consequences** (what becomes easier or harder).

## Index

ADR-0006 was written in deejay-cog and carried over when its set-history
side moved here (ecosystem-standards ADR-0020); it says so at its top. The
ADR-0001 to ADR-0005 and ADR-0007 it cites are deejay-cog's and stay there.
New records here continue from ADR-0011.

- [ADR-0006: Run on Lambda behind SQS, not Prefect on Railway](./ADR-0006-lambda-behind-sqs.md) — supersedes deejay-cog ADR-0001 and ADR-0005; amended (FIFO queue, reserved concurrency); amended by deejay-cog ADR-0007
