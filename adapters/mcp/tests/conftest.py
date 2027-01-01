"""What the tests of this folder need on Windows; elsewhere it changes nothing.

Pages that a test writes have the line ends that it wrote, and a repository that it clones has the bytes of the commit, whatever
Git for Windows was installed with. A few tests are made of something that only POSIX has."""
import os
import pathlib

import pytest

POSIX_ONLY = {
    "test_a_pipe_among_the_pages_does_not_stop_the_search": "named pipes among the files",
    "test_a_person_who_stages_and_commits_all_the_time_loses_nothing_and_takes_nothing_back": "a script for sh",
    "test_a_commit_left_open_in_an_editor_is_waited_for_and_then_nothing_is_published": "an editor that is a script for sh",
    "test_decomposed_and_invalid_names": "file names that are not Unicode",
    "test_the_leaf_is_in_the_parser_and_the_mutation_table": "a path that starts with /",
    "test_a_held_lock_is_waited_for": "select on a pipe",
}

if os.name == "nt":
    os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
    _write = pathlib.Path.write_text
    pathlib.Path.write_text = lambda self, data, encoding="utf-8", errors=None, newline="\n": _write(
        self, data, encoding=encoding, errors=errors, newline=newline)
    _read = pathlib.Path.read_text
    pathlib.Path.read_text = lambda self, encoding="utf-8", errors=None, **more: _read(self, encoding=encoding, errors=errors, **more)

    def pytest_collection_modifyitems(items):
        for item in items:
            why = POSIX_ONLY.get(getattr(item, "originalname", None) or item.name)
            if why:
                item.add_marker(pytest.mark.skip(reason=f"POSIX only: {why}"))
