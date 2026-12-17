# Security policy

## Reporting a problem

Please report a vulnerability privately and do not open a public issue for it. Use the
repository's private vulnerability reporting: open the Security tab and choose "Report a
vulnerability". Include the version (`aef --version`), what you did, what you expected and what
happened.

We will acknowledge the report, work on a fix with you and credit you in the changelog if you
wish.

## Scope

`aef` only talks to loopback addresses and to the emulators it starts itself. It never calls AWS.
A way to make it reach beyond loopback, run a shell, or read or write outside its own
directories is a security problem, so please report it.
