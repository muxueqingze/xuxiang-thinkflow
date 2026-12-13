"""ThinkFlow tests and local fixtures for unittest discovery."""
from fnmatch import fnmatchcase
from inspect import isfunction
import unittest


def function_tests(namespace):
    """Register plain functions with unittest, including its -k name filter."""
    def load_tests(loader, suite, pattern):
        for name, test in namespace.items():
            if not name.startswith("test_") or not isfunction(test) or test.__module__ != namespace["__name__"]:
                continue
            full_name = f"{test.__module__}.{name}"
            if not loader.testNamePatterns or any(fnmatchcase(full_name, p) for p in loader.testNamePatterns):
                suite.addTest(unittest.FunctionTestCase(test))
        return suite

    return load_tests
