# Contributing

Thanks for helping. This project runs AWS's published fidelity suite against third-party AWS
emulators and reports what it sees, so changes must keep the method neutral and the results
reproducible.

## Set up

```sh
uv sync --frozen
```

## Check your change

Run all four before you open a pull request; CI runs the same ones.

```sh
uv run pytest -q tests
uv run ruff check .
uv run ruff format --check .
uv run pyright
```

The tests are hermetic: they use loopback only and start no `docker`, `git` or `uv`.

## Ground rules

- Never call AWS, and never read credentials for your own use.
- Do not add a dependency without discussing it in an issue first.
- No shell strings: run programs with argument lists.
- Keep pull requests small and say in the description what you checked.

## Pull requests

Open them from a branch of your fork. Describe the change and why it is needed. A maintainer
will review it; please be patient and kind in the discussion.
