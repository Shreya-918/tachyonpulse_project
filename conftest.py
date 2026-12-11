"""Root conftest: makes the repository root importable in every test run.

Keeping this file at the root means `pytest` and `python -m pytest` both resolve
`import pulse...` without installing the package.
"""
