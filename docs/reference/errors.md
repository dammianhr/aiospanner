---
title: "Error classes reference"
description: "Reference for the aiospanner exception classes: every Cloud Spanner error is an aiospanner.Error subclass that keeps the client error as its cause."
---

# Errors

Every database error is a subclass of `aiospanner.Error` and keeps the client's exception as `__cause__`. `ConfigurationError` and `InvalidVectorQueryError` are `ValueError` subclasses instead, raised before anything reaches Spanner. Learn how to handle them in [Errors](../advanced/errors.md).

```python
from aiospanner import IntegrityError, TransactionAbortedError
```

::: aiospanner.errors
    options:
      show_root_heading: false
      show_root_toc_entry: false
      members:
        - Error
        - Warning
        - InterfaceError
        - DatabaseError
        - DataError
        - OperationalError
        - TransactionAbortedError
        - IntegrityError
        - InternalError
        - ProgrammingError
        - NotSupportedError
        - ConfigurationError
        - InvalidVectorQueryError
