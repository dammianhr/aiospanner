# Graph queries

The functions that run Spanner Graph queries from SQLAlchemy. Learn them in [Graph queries](../tutorial/graph-queries.md).

```python
from aiospanner.sqlalchemy import gql, graph_table, quote_identifier
```

## Statements { #statements }

::: aiospanner.sqlalchemy.graph.gql

::: aiospanner.sqlalchemy.graph.graph_table

## Names { #names }

::: aiospanner.sqlalchemy.graph.quote_identifier

## Results { #results }

`SAFE_TO_JSON(n)` returns a JSON value, which both backends decode to a `dict`. These `TypedDict` types describe it:

::: aiospanner.sqlalchemy.graph.GraphNodeJSON

::: aiospanner.sqlalchemy.graph.GraphEdgeJSON

`GraphElementJSON` is `GraphNodeJSON | GraphEdgeJSON`, and a path is a `list` of them.
