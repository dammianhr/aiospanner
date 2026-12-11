---
description: "API reference for the Vector column type and the distance functions of aiospanner, for vector search on Cloud Spanner."
---

# Vector search

The vector column type and the distance functions. Learn them in [Vector search](../tutorial/vector-search.md) and [Vector indexes](../tutorial/vector-indexes.md). Vector index options are keyword arguments of `sqlalchemy.Index`, listed in [Schema options](schema-options.md#vector-index-options).

```python
from aiospanner.sqlalchemy import (
    Vector,
    cosine_distance, euclidean_distance, dot_product,
    approx_cosine_distance, approx_euclidean_distance, approx_dot_product,
)
```

::: aiospanner.sqlalchemy.types.Vector

## Exact distance (KNN) { #exact-distance-knn }

::: aiospanner.sqlalchemy.vector.cosine_distance

::: aiospanner.sqlalchemy.vector.euclidean_distance

::: aiospanner.sqlalchemy.vector.dot_product

## Approximate distance (ANN) { #approximate-distance-ann }

::: aiospanner.sqlalchemy.vector.approx_cosine_distance

::: aiospanner.sqlalchemy.vector.approx_euclidean_distance

::: aiospanner.sqlalchemy.vector.approx_dot_product
