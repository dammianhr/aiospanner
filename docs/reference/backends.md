# Backends

A backend is the only code that calls the Spanner client. The dialect, the DB-API and `Database` all run on one. Learn how to choose and share them in [Backends](../advanced/backends.md).

```python
from aiospanner.backends import Backend, create_backend
```

::: aiospanner.backends.create_backend

::: aiospanner.backends.base.Backend

::: aiospanner.backends.native.NativeBackend
    options:
      members: false

::: aiospanner.backends.threaded.ThreadedBackend
    options:
      members: false
