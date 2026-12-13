"""The languages The Smithy builds and tests in, one row each (base work step 2): a code file's endings, what a test
file is called, and how the Sandbox runs one test. Every "is this a test?" asks here, so a language is never half
known (fault 46).

The syntax checkers are their own table (smithy_checkers.CHECKERS). The guards that keep a test from being weakened
read Python (smithy_jobs) and JavaScript (smithy_tests_js, step 2b). A new language is a row here, its checker, and
its guards."""
import re
from dataclasses import dataclass
from pathlib import PurePosixPath


@dataclass(frozen=True)
class Lang:
    name: str
    exts: tuple[str, ...]          # its code files' endings, lower case
    test: re.Pattern               # a test file's name
    run: str                       # the Sandbox's command for one test; {test} is the file

    def is_test(self, rel: str) -> bool:
        return bool(self.test.match(PurePosixPath(str(rel).replace("\\", "/")).name))


PYTHON = Lang("Python", (".py",), re.compile(r"(?i)^(?:test_\w*|\w*_test)\.py$"), "C:\\Py\\python.exe {test}")
JAVASCRIPT = Lang("JavaScript", (".js", ".mjs", ".cjs"),
                  re.compile(r"(?i)^(?:test[_-][\w.-]*|[\w.-]*[._]test)\.[mc]?js$"), "C:\\Node\\node.exe {test}")
LANGS = (PYTHON, JAVASCRIPT)


def lang_of(rel: str) -> Lang | None:
    """The language a file is written in, by its ending; None for any other file (data, docs)."""
    end = PurePosixPath(str(rel).replace("\\", "/")).suffix.lower()
    return next((x for x in LANGS if end in x.exts), None)


def test_lang(rel: str) -> Lang | None:
    """The language of a test file; None when it isn't one."""
    return next((x for x in LANGS if x.is_test(rel)), None)


def is_test(rel: str) -> bool:
    """A test file, in any language The Smithy knows."""
    return test_lang(rel) is not None
