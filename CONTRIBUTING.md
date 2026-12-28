# Contributing

Bug reports and pull requests are welcome. For a bug, fill in the
[bug report form](https://github.com/KapJI/klipper-fast-cancel/issues/new?template=bug_report.yml).
It asks for your version, your config and lines from `klippy.log`.

## Run the checks

Run these from the repository root before you open a pull request:

```sh
python3 -m unittest discover -s tests -v
shellcheck install.sh
uvx prek run --all-files
```

The tests use only the Python standard library and need no printer. The last
command needs [uv](https://docs.astral.sh/uv/). It downloads the linters, the
formatter and the type checker, and runs the same checks as CI, including
`shellcheck`. It fails when it reformats a file: review the change, then run it
again.

CI also runs the tests on several Python versions. To try the oldest one:

```sh
uv run --no-project --python 3.9 python -m unittest discover -s tests
```

## Write a change

- `fast_cancel.py` runs inside Klipper. Use only the standard library, keep it
  compatible with Python 3.9, and wait only through Klipper's reactor.
- Give new code in `fast_cancel.py` type hints. Klipper has none, so if you use
  another part of Klipper, describe it in the `if TYPE_CHECKING:` block. Imports
  that only the hints need go there too. Fix what the type checker reports
  instead of adding an ignore comment.
- Add a test that fails without your change. The fakes in
  `tests/test_fast_cancel.py` simulate time, so waits finish at once.
- Renaming a command or option, or changing a default, breaks people's
  macros. Say so in the pull request and in `CHANGELOG.md`.

## Find the code behind a bug report

At startup the module logs `fast_cancel: module version $Id: ... $`. The ID is
git's hash of the committed `fast_cancel.py`, not of a commit. This finds the
commit that added it:

```sh
git log --reverse --oneline --find-object=ID -- fast_cancel.py
```

The first line is that commit. The next one, if any, is the commit that replaced
it. No output means that the ID is not in this repository's history. A bare
`$Id$` means that the file was not checked out by git.

## License

Contributions are distributed under the [GNU GPLv3](LICENSE), like the rest of
the project. Start each new source file with the same license note as
`fast_cancel.py`.
