---
title: "Test helpers reference"
description: "Reference for the aiospanner emulator helpers and the pytest plugin that create and drop Cloud Spanner emulator databases for tests."
---

# Testing

Helpers for the Spanner emulator and the pytest plugin. Learn them in [Test with the emulator](../tutorial/testing.md). Install the `testing` extra for the plugin.

```python
from aiospanner.testing import create_database, drop_database, emulator_host
```

## Emulator helpers { #emulator-helpers }

::: aiospanner.testing.emulator.create_database

::: aiospanner.testing.emulator.drop_database

::: aiospanner.testing.emulator.emulator_host

## pytest plugin { #pytest-plugin }

::: aiospanner.testing.pytest_plugin
    options:
      show_root_heading: false
      show_root_toc_entry: false
      members:
        - spanner_database_factory
        - spanner_database_path
        - spanner_pg_database_path
        - DatabaseFactory
