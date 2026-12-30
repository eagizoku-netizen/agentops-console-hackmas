#!/usr/bin/env python3
"""Run every test_* function in test_*.py (no pytest needed)."""
import importlib, pathlib, sys, traceback

passed = failed = 0
for path in sorted(pathlib.Path(__file__).parent.glob("test_*.py")):
    mod = importlib.import_module(path.stem)
    for name in sorted(n for n in dir(mod) if n.startswith("test_")):
        try:
            getattr(mod, name)()
            passed += 1
        except Exception:
            failed += 1
            print("FAIL", path.stem, name)
            traceback.print_exc()
print(f"{passed} passed, {failed} failed")
sys.exit(1 if failed or not passed else 0)
