# Graph queries and schema

The functions that run Spanner Graph queries from SQLAlchemy, and the objects that declare a property graph. Learn them in [Graph queries](../tutorial/graph-queries.md) and [Graph schema](../tutorial/graph-schema.md).

```python
from aiospanner.sqlalchemy import gql, graph_table, quote_identifier
from aiospanner.sqlalchemy import (
    PropertyGraph, NodeTable, EdgeTable, NodeReference,
    GraphLabel, DefaultLabel, AllColumns, NoProperties, Properties,
    CreatePropertyGraph, DropPropertyGraph, property_graphs,
)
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

## Declare a graph { #declare-a-graph }

::: aiospanner.sqlalchemy.property_graph.PropertyGraph

::: aiospanner.sqlalchemy.property_graph.NodeTable

::: aiospanner.sqlalchemy.property_graph.EdgeTable

::: aiospanner.sqlalchemy.property_graph.NodeReference

::: aiospanner.sqlalchemy.property_graph.GraphLabel

::: aiospanner.sqlalchemy.property_graph.DefaultLabel

::: aiospanner.sqlalchemy.property_graph.AllColumns

::: aiospanner.sqlalchemy.property_graph.NoProperties

::: aiospanner.sqlalchemy.property_graph.Properties

::: aiospanner.sqlalchemy.property_graph.property_graphs

## DDL { #ddl }

::: aiospanner.sqlalchemy.property_graph.CreatePropertyGraph

::: aiospanner.sqlalchemy.property_graph.DropPropertyGraph
