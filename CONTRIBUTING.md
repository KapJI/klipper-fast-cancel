# Contributing

Bug reports and pull requests are welcome. For a bug, include your start macro
and the part of `klippy.log` around the cancel.

## Run the checks

Run these from the repository root before you open a pull request:

```sh
python3 -m unittest discover -s tests -v
shellcheck install.sh
uvx prek run --all-files
```

The tests use only the Python standard library and need no printer. The last
command needs [uv](https://docs.astral.sh/uv/). It downloads the linters and
runs the same checks as CI, including `shellcheck`.

CI also runs the tests on several Python versions. To try the oldest one:

```sh
uv run --no-project --python 3.9 python -m unittest discover -s tests
```

## Write a change

- `cancel_guard.py` runs inside Klipper. Use only the standard library, keep it
  compatible with Python 3.9, and wait only through Klipper's reactor.
- Follow the style of Klipper's own extras. There is no automatic formatter.
- Add a test that fails without your change. The fakes in
  `tests/test_cancel_guard.py` simulate time, so waits finish at once.
- Renaming a command or option, or changing a default, breaks people's
  macros. Say so in the pull request and in `CHANGELOG.md`.

## License

Contributions are distributed under the [GNU GPLv3](LICENSE), like the rest of
the project. Start each new source file with the same license note as
`cancel_guard.py`.
