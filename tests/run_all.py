"""Run ThinkFlow tests without external test dependencies."""

from pathlib import Path
import sys
import unittest


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    tests = Path(__file__).resolve().parent
    suite = unittest.defaultTestLoader.discover(str(tests), pattern='test_*.py', top_level_dir=str(tests.parent))
    if not unittest.TextTestRunner(verbosity=1).run(suite).wasSuccessful():
        raise SystemExit(1)
    print("全部测试通过 ✓")


if __name__ == "__main__":
    main()
