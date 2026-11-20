"""Give bundled workspace code and plugin scripts normal Python import paths."""
import sys
import types


if __name__ == "__main__":
    if len(sys.argv) > 1:
        import os
        import runpy

        sys.argv = sys.argv[1:]
        sys.path.insert(0, os.path.dirname(os.path.abspath(sys.argv[0])))
        runpy.run_path(sys.argv[0], run_name="__main__")
        sys.exit(0)
    # The embeddable ._pth deliberately omits cwd; tf-python runs workspace code.
    sys.path.insert(0, "")  # Like python -, imports follow cwd even after chdir.
    sys.argv = ["-"]
    source = sys.stdin.buffer.read()
    main = types.ModuleType("__main__")
    main.__file__ = "<stdin>"
    main.__cached__ = None
    sys.modules["__main__"] = main
    exec(compile(source, "<stdin>", "exec"), main.__dict__)
