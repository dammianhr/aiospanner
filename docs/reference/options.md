---
description: "Reference for the aiospanner configuration, request options, write objects, results and transaction options used by the data API."
---

# Options and results

Configuration, per-request options and the objects the data API returns. Learn them in [Data API in depth](../advanced/data-api.md) and [Request priority and tags](../advanced/request-options.md).

```python
from aiospanner import (
    BatchLimits, DatabaseConfig, DatabasePath, Mutation, ReadOptions, ResultSet, TransactionOptions,
)
```

## Configuration { #configuration }

::: aiospanner.config.DatabaseConfig

::: aiospanner.config.DatabasePath

## Request options { #request-options }

::: aiospanner.backends.base.ReadOptions

::: aiospanner.backends.base.TransactionOptions

## Writes { #writes }

::: aiospanner.backends.base.Mutation

::: aiospanner.limits.BatchLimits

## Results { #results }

::: aiospanner.backends.base.ResultSet

::: aiospanner.backends.base.Column

::: aiospanner.backends.base.CommitResult

::: aiospanner.backends.base.BatchWriteResult

::: aiospanner.backends.base.Statement

## Transactions { #transactions }

::: aiospanner.backends.base.ReadWriteTransaction

::: aiospanner.backends.base.ReadOnlyTransaction
